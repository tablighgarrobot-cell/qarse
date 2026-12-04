import os, asyncio, sqlite3, json, logging, re, unicodedata, html, secrets, time, base64, io, mimetypes
from html import escape as html_escape
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from marketplace_store import Store, player_key as canonical_player_key
from sqlite_fsm import SQLiteFSMStorage
from emoji_utils import (
    apply_premium_emojis, load_emoji_config, plain_text_from_html, render_team_display, standard_emojis,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
TOKEN = os.getenv('BOT_TOKEN', '').strip()
OWNER_RAW = os.getenv('OWNER_ID', '').strip()
if not TOKEN or not OWNER_RAW or not OWNER_RAW.isdigit() or int(OWNER_RAW) <= 0:
    raise RuntimeError('لطفاً BOT_TOKEN و OWNER_ID معتبر را در Environment تنظیم کنید')
OWNER = int(OWNER_RAW)

def normalize_channel_id(raw):
    value = (raw or '').strip().strip('\"\'')
    if not value:
        return ''
    if re.fullmatch(r'-?\d+', value):
        chat_id = int(value)
        if chat_id >= 0:
            raise ValueError('شناسه عددی کانال باید منفی باشد و معمولاً با -100 شروع شود')
        return chat_id
    if value.startswith('https://t.me/') or value.startswith('http://t.me/'):
        value = value.split('t.me/', 1)[1].split('?', 1)[0].strip('/')
        if value.startswith('+') or value.startswith('joinchat/'):
            raise ValueError('برای کانال خصوصی باید شناسه عددی منفی کانال (معمولاً با -100) وارد شود، نه لینک دعوت')
    if value.startswith('@'):
        value = value[1:]
    if not re.fullmatch(r'[A-Za-z0-9_]{5,}', value):
        raise ValueError('CHANNEL_ID باید شناسه عددی کانال یا نام کاربری عمومی کانال باشد')
    return '@' + value

try:
    CHANNEL = normalize_channel_id(os.getenv('CHANNEL_ID', ''))
except ValueError as exc:
    raise RuntimeError(f'CHANNEL_ID نامعتبر است: {exc}') from exc
DB = os.getenv('DB_PATH', 'market.db').strip() or 'market.db'

# --- Premium Emoji Configuration ---
EMOJI_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'premium_emojis.json')
CUSTOM_EMOJIS, TEAM_LOGOS, TEAM_LOGO_FALLBACKS = load_emoji_config(EMOJI_CONFIG_PATH)

# Telegram permits custom emoji in private/group messages only when the bot
# meets its Premium/Fragment eligibility rules. For channels, the eligibility
# is stricter: the bot must have purchased additional usernames on Fragment.
# We try custom emoji once by default, then remember the standard fallback if
# Telegram rejects them. Set BOT_CUSTOM_EMOJI=0 or CHANNEL_CUSTOM_EMOJI=0 to
# force ordinary Unicode emoji from the start.
def _emoji_enabled(raw_value):
    return str(raw_value or 'auto').strip().lower() not in {'0', 'false', 'no', 'off', 'disabled'}

BOT_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('BOT_CUSTOM_EMOJI', 'auto')) else False
BUTTON_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('BOT_BUTTON_CUSTOM_EMOJI', os.getenv('BOT_CUSTOM_EMOJI', 'auto'))) else False
CHANNEL_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('CHANNEL_CUSTOM_EMOJI', 'auto')) else False


def pe(text):
    """Convert configured Unicode emoji to Telegram custom-emoji HTML tags."""
    return apply_premium_emojis(text, CUSTOM_EMOJIS)


def plain_emojis(text):
    """Remove custom-emoji markup and keep its ordinary Unicode fallback."""
    return standard_emojis(text)

def team_display(name):
    """Render a club's premium logo with its own relevant Unicode fallback."""
    rendered = render_team_display(name, TEAM_LOGOS, TEAM_LOGO_FALLBACKS)
    return rendered if rendered is not None else pe(html_escape(str(name or '')))

def team_keyboard_display(name):
    """Plain team label used as the button text; the logo is a Telegram button icon."""
    return clean_input(str(name or ''))


def _team_match_key(value):
    value = unicodedata.normalize('NFKC', str(value or '')).casefold()
    value = value.replace('\u200c', '').replace('\u200b', '').replace('\ufeff', '')
    return re.sub(r'\s+', ' ', value).strip()


def _team_logo_data(name):
    wanted = _team_match_key(clean_input(name))
    for team_name, emoji_id in TEAM_LOGOS.items():
        if _team_match_key(team_name) == wanted:
            return str(emoji_id), TEAM_LOGO_FALLBACKS.get(team_name, '⚽')
    for team_name, fallback in TEAM_LOGO_FALLBACKS.items():
        if _team_match_key(team_name) == wanted:
            return None, fallback
    return None, '⚽'


def team_keyboard_button(name):
    """Use the club's real premium logo in supported Telegram keyboards."""
    emoji_id, fallback = _team_logo_data(name)
    label = team_keyboard_display(name)
    if emoji_id:
        return KeyboardButton(text=label, icon_custom_emoji_id=emoji_id, style='primary')
    return KeyboardButton(text=f'{fallback} {label}'.strip(), style='primary')


def team_keyboard_markup(teams):
    buttons = [team_keyboard_button(row['name']) for row in teams]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True,
                               input_field_placeholder='تیم موردنظر را انتخاب کنید…')


def _custom_icon_fallbacks():
    fallbacks = {str(emoji_id): emoji for emoji, emoji_id in CUSTOM_EMOJIS.items()}
    fallbacks.update({str(emoji_id): TEAM_LOGO_FALLBACKS.get(name, '⚽')
                      for name, emoji_id in TEAM_LOGOS.items()})
    return fallbacks


CUSTOM_ICON_FALLBACKS = _custom_icon_fallbacks()


def _button_style(label, default='primary'):
    value = str(label or '').casefold()
    if any(word in value for word in ('لغو', 'حذف', 'رد ', 'رد خرید', 'cancel', 'delete', 'reject')):
        return 'danger'
    if any(word in value for word in ('تأیید', 'تایید', 'نهایی', 'ثبت', 'approve', 'confirm')):
        return 'success'
    return default


def inline_button(label, callback_data, style=None):
    """Create a styled inline button and promote a leading emoji to its premium icon."""
    raw = str(label or '')
    icon_id = None
    fallback = None

    custom_tag = re.match(
        r'^\s*<tg-emoji\b[^>]*emoji-id=[\"\']?(\d+)[\"\']?[^>]*>(.*?)</tg-emoji>\s*',
        raw, flags=re.IGNORECASE | re.DOTALL
    )
    if custom_tag:
        icon_id = custom_tag.group(1)
        fallback = standard_emojis(custom_tag.group(2))
        raw = raw[custom_tag.end():]
    else:
        for emoji, candidate_id in sorted(CUSTOM_EMOJIS.items(), key=lambda item: len(item[0]), reverse=True):
            if raw.startswith(emoji):
                icon_id = str(candidate_id)
                fallback = emoji
                raw = raw[len(emoji):].lstrip()
                break

    text = plain_emojis(raw).strip()
    kwargs = {'text': text, 'callback_data': callback_data,
              'style': style or _button_style(label)}
    if icon_id and icon_id.isdigit():
        kwargs['icon_custom_emoji_id'] = icon_id
    elif fallback:
        kwargs['text'] = f'{fallback} {text}'.strip()
    return InlineKeyboardButton(**kwargs)


def _markup_buttons(markup):
    if isinstance(markup, ReplyKeyboardMarkup):
        for row in markup.keyboard:
            yield from row
    elif isinstance(markup, InlineKeyboardMarkup):
        for row in markup.inline_keyboard:
            yield from row


def _markup_has_custom_icons(markup):
    return any(getattr(button, 'icon_custom_emoji_id', None) for button in _markup_buttons(markup)) if markup else False


def _markup_with_fallback_icons(markup, *, drop_styles=False):
    """Remove Premium button icons and put their Unicode equivalents in button text."""
    if isinstance(markup, ReplyKeyboardMarkup):
        rows = []
        for row in markup.keyboard:
            new_row = []
            for button in row:
                emoji_id = getattr(button, 'icon_custom_emoji_id', None)
                text = button.text
                if emoji_id:
                    fallback = CUSTOM_ICON_FALLBACKS.get(str(emoji_id), '⚽')
                    text = f'{fallback} {text}'.strip()
                update = {'text': text, 'icon_custom_emoji_id': None}
                if drop_styles:
                    update['style'] = None
                new_row.append(button.model_copy(update=update))
            rows.append(new_row)
        return markup.model_copy(update={'keyboard': rows})
    if isinstance(markup, InlineKeyboardMarkup):
        rows = []
        for row in markup.inline_keyboard:
            new_row = []
            for button in row:
                emoji_id = getattr(button, 'icon_custom_emoji_id', None)
                text = button.text
                if emoji_id:
                    fallback = CUSTOM_ICON_FALLBACKS.get(str(emoji_id), '⚽')
                    text = f'{fallback} {text}'.strip()
                update = {'text': text, 'icon_custom_emoji_id': None}
                if drop_styles:
                    update['style'] = None
                new_row.append(button.model_copy(update=update))
            rows.append(new_row)
        return markup.model_copy(update={'inline_keyboard': rows})
    return markup


def _button_feature_rejected(exc):
    message = str(exc).casefold()
    return any(term in message for term in (
        'icon_custom_emoji_id', 'icon-custom-emoji-id', 'keyboardbuttonstyle', 'inlinekeyboardbuttonstyle',
        'button style', 'button_style', 'style field', 'custom emoji icon'
    ))

def player_key(value):
    return canonical_player_key(value)


def ascii_digits(value):
    table = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
    return (value or '').translate(table)



def parse_bounded_int(raw, *, minimum=0, maximum=10**12):
    value = ascii_digits(str(raw or '').replace(',', '').replace('٬', '').strip())
    if not value or len(value) > len(str(maximum)) or not value.isdigit():
        raise ValueError('عدد نامعتبر است')
    number = int(value)
    if number < minimum or number > maximum:
        raise ValueError('عدد خارج از محدوده است')
    return number

def clean_input(text):
    """Strip team badges, country flags and custom-emoji markup from selected labels."""
    text = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', '', str(text or ''), flags=re.DOTALL)
    for flag in ('🏟', '🇬🇧', '🇪🇸', '🇮🇹', '🇩🇪', '🇫🇷'):
        text = text.replace(flag, '')
    # Reply-keyboard team labels use ordinary club-specific fallbacks. Remove them
    # before matching the label to a stored team name. Longest first avoids partials.
    for fallback in sorted(set(TEAM_LOGO_FALLBACKS.values()), key=len, reverse=True):
        text = text.replace(fallback, '')
    return re.sub(r'\s+', ' ', text).strip()
# -----------------------------

if DB != ':memory:':
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
d = sqlite3.connect(DB, check_same_thread=False, timeout=15)
d.row_factory = sqlite3.Row
d.execute('PRAGMA foreign_keys=ON')
d.execute('PRAGMA busy_timeout=15000')
d.execute('PRAGMA journal_mode=WAL')
d.executescript('''
CREATE TABLE IF NOT EXISTS owners(tg INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS teams(id INTEGER PRIMARY KEY, tg INTEGER UNIQUE, name TEXT UNIQUE, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS team_managers(team_id INTEGER NOT NULL, tg INTEGER NOT NULL UNIQUE, PRIMARY KEY(team_id,tg), FOREIGN KEY(team_id) REFERENCES teams(id));
CREATE TABLE IF NOT EXISTS pending_teams(name TEXT PRIMARY KEY, username TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS deals(id INTEGER PRIMARY KEY, player TEXT, pos TEXT, old INTEGER, new INTEGER, amount INTEGER, duration TEXT, status TEXT, turn INTEGER, proposer INTEGER);
CREATE TABLE IF NOT EXISTS team_emoji_overrides(
    team_name TEXT PRIMARY KEY,
    emoji_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
''');
# Apply admin corrections from the persistent database after static defaults are loaded.
for _emoji_override in d.execute('SELECT team_name, emoji_id FROM team_emoji_overrides').fetchall():
    if _emoji_override['team_name'] in TEAM_LOGOS and str(_emoji_override['emoji_id']).isdigit():
        TEAM_LOGOS[_emoji_override['team_name']] = str(_emoji_override['emoji_id'])
CUSTOM_ICON_FALLBACKS.clear()
CUSTOM_ICON_FALLBACKS.update(_custom_icon_fallbacks())
d.executescript('''
CREATE TABLE IF NOT EXISTS player_ownership(
    player_key TEXT PRIMARY KEY,
    player TEXT NOT NULL,
    team_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(team_id) REFERENCES teams(id)
);
CREATE TABLE IF NOT EXISTS player_listings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player TEXT NOT NULL,
    player_key TEXT NOT NULL,
    seller_team INTEGER NOT NULL,
    price INTEGER NOT NULL CHECK(price >= 0),
    status TEXT NOT NULL DEFAULT 'active',
    buyer_team INTEGER,
    buyer_tg INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(seller_team) REFERENCES teams(id),
    FOREIGN KEY(buyer_team) REFERENCES teams(id)
);
CREATE INDEX IF NOT EXISTS idx_player_listings_status ON player_listings(status, id DESC);
CREATE INDEX IF NOT EXISTS idx_player_listings_key ON player_listings(player_key, status);
''')
 

for _column, _definition in (("swap_player", "TEXT"), ("swap_cash", "INTEGER DEFAULT 0"), ("turn_team", "INTEGER")):
 try: d.execute(f'ALTER TABLE deals ADD COLUMN {_column} {_definition}')
 except sqlite3.OperationalError as _e:
  if 'duplicate column name' not in str(_e).lower(): raise
d.execute('INSERT OR IGNORE INTO owners(tg) VALUES(?)',(OWNER,))

SEED_TEAMS = [
('🇬🇧 منچسترسیتی','PvLoc'),('🇬🇧 لیورپول','SHSPBH_10'),('🇬🇧 آرسنال','HP_AMYT'),('🇬🇧 چلسی','mahanam47'),('🇬🇧 منچستریونایتد','DarkLineDX'),('🇬🇧 تاتنهام','KaDurant'),('🇬🇧 استون ویلا','Liv_41148'),('🇬🇧 نیوکاسل','Arman_arm17'),('🇬🇧 برایتون','mohamadovg'),('🇬🇧 ناتینگهام فارست','SaM5uz'),('🇬🇧 وستهم','AntonyR14'),('🇬🇧 بورنموث','Gojo_7777'),('🇬🇧 برنتفورد','Alone55776'),('🇬🇧 کریستال پالاس','ABTINI654'),('🇬🇧 فولام','armanam17'),('🇬🇧 ولورهمپتون','sadra_citi'),('🇬🇧 اورتون','6886134800'),('🇬🇧 لسترسیتی','Cero_Miedo12'),('🇬🇧 ساوتهمپتون','AmirHossein_Zanjaniii'),('🇬🇧 ایپسویچ تاون','a_Manchester_fan'),
('🇪🇸 رئال مادرید','HA76500o'),('🇪🇸 بارسلونا','parsa_pzz'),('🇪🇸 اتلتیکو مادرید','Sohiisa10'),('🇪🇸 اتلتیک بیلبائو','MehradX7'),('🇪🇸 رئال سوسیداد','Amir_1819A_L'),('🇪🇸 رئال بتیس','Pandagh45'),('🇪🇸 ویارئال','Lathbruki'),('🇪🇸 والنسیا','Mandelorian_09'),('🇪🇸 خیرونا','Mountain_Guardian26'),('🇪🇸 سویا','dirty_justice'),('🇪🇸 سلتاویگو','AMIR_HH_91'),('🇪🇸 اوساسونا','nobody_12455'),('🇪🇸 آلاوس','Naweed84'),('🇪🇸 ختافه','At113k'),('🇪🇸 مایورکا','xTaNoL'),('🇪🇸 رایو وایکانو','Amir_Sh1390'),('🇪🇸 لگانس','Devil_02008'),('🇪🇸 اسپانیول','Amjvc'),('🇪🇸 وایادولید','Callme_sepi'),('🇪🇸 لاس پالماس','SoHeiL_BaRcA'),
('🇮🇹 اینتر','AMIRPIK34'),('🇮🇹 میلان','AMIRKBIRR'),('🇮🇹 یوونتوس','IT1black'),('🇮🇹 ناپولی','KIANHOSINY17'),('🇮🇹 رم','BloodyWarForReVenge'),('🇮🇹 لاتزیو','Gr7mjo'),('🇮🇹 آتالانتا','Ygbm1123'),('🇮🇹 بولونیا','Amirhoseein427'),('🇮🇹 فیورنتینا','SEGMABOY8'),('🇮🇹 تورینو','Mehrad_HZ'),('🇮🇹 جنوا','Z_Wander'),('🇮🇹 مونزا','Amirsam12342678'),('🇮🇹 لچه','AMIRYAMAL100000'),('🇮🇹 اودینزه','KNmadrid'),('🇮🇹 کالیاری','Zel_al_sultaneh_87'),('🇮🇹 پارما','Pofiozhastam'),('🇮🇹 کومو','Pouyan27t'),('🇮🇹 ورونا','POUYA_TUG'),('🇮🇹 پیزا','AMIR_AZ_09'),('🇮🇹 ساسولو','PvHaZhiR'),
('🇩🇪 بایرن مونیخ','Mahdiyarw_rznw3'),('🇩🇪 دورتموند','MR_YELLOW1144'),('🇩🇪 بایرلورکوزن','NAVID_HB021'),('🇩🇪 لایپزیگ','Amir_Yeager1248'),('🇩🇪 اشتوتگارت','aalirez102'),('🇩🇪 مونشن‌گلادباخ','MeAcrisius'),('🇩🇪 وولفسبورگ','Amirrezaforoutan00'),('🇩🇪 فرایبورگ','dash_MeHrSaM'),('🇩🇪 ماینتس','RED_DE7IL'),('🇩🇪 وردربرمن','ARMINO18'),('🇩🇪 یونیون برلین','Ho3einkhorshidvand'),('🇩🇪 هوفنهایم','Gholammasnoei'),('🇩🇪 آگسبورگ','Sami12359'),('🇩🇪 کلن','ABASLOTF27'),('🇩🇪 سنت پائولی','Majid_X10'),
('🇫🇷 پاری‌سن‌ژرمن','Farzam_HD'),('🇫🇷 مارسی','MATIN9023N'),('🇫🇷 موناکو','FC_catalan_arvin'),('🇫🇷 لیون','RADIN_WWA'),('🇫🇷 لیل','Shayan9sh'),('🇫🇷 نیس','Im_100RAM'),('🇫🇷 رن','Rr_Ee_Zz'),('🇫🇷 استراسبورگ','Pouya_PSNK'),('🇫🇷 تولوز','RF11_YL19'),('🇫🇷 نانت','Amirrsam77777777'),('🇫🇷 برست','amir_tooni'),('🇫🇷 اوسر','AE_ibo'),
]
for _team_name, _manager in SEED_TEAMS:
    if _manager.isdigit():
        try: d.execute('INSERT OR IGNORE INTO teams(tg,name) VALUES(?,?)',(int(_manager),_team_name))
        except sqlite3.IntegrityError: pass
    else:
        d.execute('INSERT OR IGNORE INTO pending_teams(name,username) VALUES(?,?)',(_team_name,_manager.lower()))
d.execute('INSERT OR IGNORE INTO pending_teams(name,username) VALUES(?,NULL)',('🇩🇪 فرانکفورت',))

# مدیران تیم‌ها؛ هر باشگاه می‌تواند بیش از یک مدیر داشته باشد.
TEAM_MANAGER_SEEDS = [
('🇬🇧 منچسترسیتی',7409831923),('🇬🇧 لیورپول',2068420901),('🇬🇧 آرسنال',6251326915),('🇬🇧 چلسی',7905071517),('🇬🇧 منچستریونایتد',1234914290),('🇬🇧 تاتنهام',6458760178),('🇬🇧 نیوکاسل',5654331892),('🇬🇧 برایتون',6047620181),('🇬🇧 ناتینگهام فارست',8532666659),('🇬🇧 وستهم',1822948754),('🇬🇧 بورنموث',8947905353),('🇬🇧 برنتفورد',8993460367),('🇬🇧 کریستال پالاس',5933112899),('🇬🇧 ولورهمپتون',6593277488),('🇬🇧 لسترسیتی',8917115471),('🇬🇧 ایپسویچ تاون',8820295275),
('🇪🇸 رئال مادرید',7012790967),('🇪🇸 بارسلونا',8456938029),('🇪🇸 اتلتیکو مادرید',6356234225),('🇪🇸 اتلتیک بیلبائو',6239684139),('🇪🇸 رئال سوسیداد',8490279211),('🇪🇸 خیرونا',6417753400),('🇪🇸 سویا',8286727336),('🇪🇸 اوساسونا',7679432229),('🇪🇸 آلاوس',7681655893),('🇪🇸 ختافه',1945354665),('🇪🇸 مایورکا',6984675838),('🇪🇸 رایو وایکانو',7658275487),('🇪🇸 لگانس',6826004248),('🇪🇸 اسپانیول',6013907117),('🇪🇸 وایادولید',5464604844),('🇪🇸 لاس پالماس',8913526186),
('🇮🇹 اینتر',8402726593),('🇮🇹 میلان',6438740759),('🇮🇹 یوونتوس',7871961856),('🇮🇹 ناپولی',8641678396),('🇮🇹 رم',7973967188),('🇮🇹 لاتزیو',8863136909),('🇮🇹 آتالانتا',8828832257),('🇮🇹 بولونیا',7758940956),('🇮🇹 فیورنتینا',607498837),('🇮🇹 تورینو',6691583472),('🇮🇹 جنوا',6158589205),('🇮🇹 لچه',8862999773),('🇮🇹 اودینزه',6455252698),('🇮🇹 کالیاری',1244473240),('🇮🇹 پارما',1023296673),('🇮🇹 کومو',8886537420),('🇮🇹 پیزا',8188745731),('🇮🇹 ساسولو',8996284376),
('🇩🇪 بایرن مونیخ',7393468629),('🇩🇪 دورتموند',7379316377),('🇩🇪 بایرلورکوزن',82955270),('🇩🇪 لایپزیگ',7747654074),('🇩🇪 فرانکفورت',7231713859),('🇩🇪 اشتوتگارت',7743082044),('🇩🇪 مونشن‌گلادباخ',8835209821),('🇩🇪 مونشن‌گلادباخ',8486855343),('🇩🇪 وولفسبورگ',2026335122),('🇩🇪 فرایبورگ',9015552527),('🇩🇪 ماینتس',6332459703),('🇩🇪 وردربرمن',1784657034),('🇩🇪 یونیون برلین',7082046077),('🇩🇪 کلن',7473576698),('🇩🇪 سنت پائولی',7952627806),
('🇫🇷 پاری‌سن‌ژرمن',537354223),('🇫🇷 مارسی',5751367884),('🇫🇷 موناکو',8161471711),('🇫🇷 لیون',6808610790),('🇫🇷 لیل',6534679385),('🇫🇷 رن',1963020570),('🇫🇷 استراسبورگ',8831957232),('🇫🇷 تولوز',7373833440),('🇫🇷 نانت',5922511929),('🇫🇷 برست',7437077774),('🇫🇷 اوسر',7081068770),
]
for _name, _tg in TEAM_MANAGER_SEEDS:
    _row = d.execute('SELECT id,tg FROM teams WHERE name=?', (_name,)).fetchone()
    if _row is None:
        try:
            cur = d.execute('INSERT INTO teams(tg,name) VALUES(?,?)', (_tg,_name))
            _team_id = cur.lastrowid
        except sqlite3.IntegrityError:
            _row = d.execute('SELECT id,tg FROM teams WHERE tg=?', (_tg,)).fetchone()
            if _row is None: continue
            _team_id = _row['id']
    else:
        _team_id = _row['id']
    try: d.execute('INSERT OR IGNORE INTO team_managers(team_id,tg) VALUES(?,?)', (_team_id,_tg))
    except sqlite3.IntegrityError: pass
# مدیر اصلی قدیمی نیز در جدول مدیران ثبت شود.
d.execute('INSERT OR IGNORE INTO team_managers(team_id,tg) SELECT id,tg FROM teams WHERE active=1')
# مقداردهی turn_team برای قراردادهای قدیمی
try:
    d.execute('UPDATE deals SET turn_team=(SELECT tm.team_id FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=deals.turn AND t.active=1 LIMIT 1) WHERE turn_team IS NULL')
except sqlite3.OperationalError: pass
d.commit()
store = Store(d)

def q(s,a=(),one=False):
 c=d.execute(s,a)
 if c.description is None:
  d.commit()
  return c.rowcount
 r=c.fetchall()
 return (r[0] if r else None) if one else r

def norm_username(value):
 value=(value or '').strip()
 for prefix in ('https://t.me/','http://t.me/','t.me/'):
  if value.lower().startswith(prefix):
   value=value[len(prefix):]
   break
 value=value.split('?',1)[0].strip().strip('/')
 if value.startswith('@'):
  value=value[1:]
 return value.lower()

def valid_username(value):
 return 5 <= len(value) <= 32 and value.replace('_','').isalnum() and value.isascii()

def team(uid): return q('SELECT t.* FROM teams t JOIN team_managers tm ON tm.team_id=t.id WHERE tm.tg=? AND t.active=1',(uid,),True)

def find_active_team_by_display(value):
    raw = unicodedata.normalize('NFKC', str(value or '')).strip().casefold()
    if not raw:
        return None
    rows = q('SELECT * FROM teams WHERE active=1 ORDER BY name')
    # Prefer the exact keyboard label (including country flag) whenever available.
    exact = [row for row in rows if unicodedata.normalize('NFKC', str(row['name'])).strip().casefold() == raw]
    if len(exact) == 1:
        return exact[0]
    wanted = unicodedata.normalize('NFKC', clean_input(value or '')).casefold().strip()
    matches = [row for row in rows if unicodedata.normalize('NFKC', clean_input(row['name'])).casefold().strip() == wanted]
    # Do not pick an arbitrary team if stripping flags makes names ambiguous.
    return matches[0] if len(matches) == 1 else None
def manager_ids(team_id): return [r['tg'] for r in q('SELECT tm.tg FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND t.active=1',(team_id,))]
def is_turn(uid, x):
    if not x:
        return False
    # Owners may act only when the workflow explicitly addresses them.
    if owner(uid) and x['turn'] == uid:
        return True
    if x['turn_team'] is not None:
        return bool(q(
            'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
            'WHERE tm.team_id=? AND tm.tg=? AND t.active=1',
            (x['turn_team'], uid), True
        ))
    # Compatibility for legacy deals: require an active current manager, not a stale turn field alone.
    return bool(x['turn'] == uid and q(
        'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
        'WHERE tm.tg=? AND t.active=1', (uid,), True
    ))

def owner(uid): return bool(q('SELECT 1 FROM owners WHERE tg=?',(uid,),True))
def allowed(uid): return owner(uid) or bool(team(uid))

def kb(rows, style='danger'):
 return InlineKeyboardMarkup(inline_keyboard=[[inline_button(a, b, style=style) for a, b in row] for row in rows])

def _reply_button(label, emoji, style='primary'):
 icon_id = CUSTOM_EMOJIS.get(emoji)
 if icon_id:
  return KeyboardButton(text=label, icon_custom_emoji_id=str(icon_id), style=style)
 return KeyboardButton(text=f'{emoji} {label}'.strip(), style=style)

def main_kb(is_owner=False):
 rows=[
  [_reply_button('آمار', '📰', 'primary'), _reply_button('قرارداد جدید', '🤝', 'success')],
  [_reply_button('فروش بازیکن', '⚽', 'primary'), _reply_button('بازار بازیکنان', '💵', 'success')],
 ]
 if is_owner:
  rows.append([_reply_button('پنل مدیریت', '📔', 'primary')])
 return ReplyKeyboardMarkup(keyboard=rows,resize_keyboard=True, input_field_placeholder='از منوی ربات استفاده کنید…')

def admin_kb():
 return ReplyKeyboardMarkup(keyboard=[
  [_reply_button('افزودن تیم', '🏟', 'success'), _reply_button('افزودن مالک', '🤝', 'primary')],
  [KeyboardButton(text='🗑️ حذف تیم', style='danger'), KeyboardButton(text='➖ حذف مالک', style='danger')],
  [_reply_button('تیم‌ها', '🏟', 'primary'), _reply_button('قراردادها', '📔', 'primary')],
  [_reply_button('🧩 مدیریت لوگوها', '🧩', 'primary')],
  [KeyboardButton(text='🔙 منوی اصلی', style='primary')],
 ], resize_keyboard=True, input_field_placeholder='عملیات مدیریت را انتخاب کنید…')

def form(x, is_channel=False):
    player = html_escape(str(x['player'] or ''))
    position = html_escape(str(x['pos'] or ''))
    duration = html_escape(str(x['duration'] or ''))
    amount_text = f"{pe('💵')} مبلغ: {int(x['amount'] or 0):,} کا"
    if x['swap_player']:
        swap_player = html_escape(str(x['swap_player']))
        if x['swap_cash'] and int(x['swap_cash']) > 0:
            amount_text += f" (طاق با {swap_player} + {int(x['swap_cash']):,} کا)"
        else:
            amount_text += f" (طاق با {swap_player})"
    text = (
        f"⚽ <b>جزئیات قرارداد</b>\n\n"
        f"🗣️ بازیکن اصلی: {player}\n{pe('🎯')} پست بازیکن: {position}\n"
        f"✍️ تیم قبلی: {team_display(x['oldname'])}\n"
        f"{pe('🤝')} تیم جدید: {team_display(x['newname'])}\n"
        f"{amount_text}\n{pe('🗓')} مدت قرارداد: {duration}"
    )
    if not is_channel and x['swap_player']:
        text += f"\n\n🔄 <b>پیشنهاد بازیکن طاق</b>\n⚽️ بازیکن پیشنهادی: {html_escape(str(x['swap_player']))}\n💰 مبلغ اضافه همراه طاق: {int(x['swap_cash'] or 0):,} کا"
    return pe(text)

def deal(i): return q('SELECT d.*,a.name oldname,a.tg oldtg,b.name newname,b.tg newtg FROM deals d JOIN teams a ON a.id=d.old JOIN teams b ON b.id=d.new WHERE d.id=?',(i,),True)


class S(StatesGroup): bulkteams=State(); ownerid=State(); ownerremove=State(); remteamid=State(); source=State(); player=State(); pos=State(); dest=State(); amount=State(); duration=State(); edit=State(); swapname=State(); swapcash=State(); sale_player=State(); sale_price=State()

async def main():
 bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML)); dp=Dispatcher(storage=SQLiteFSMStorage(d))

 @dp.message(F.chat.type != 'private')
 async def reject_group_messages(m: Message):
  await m.answer('🔒 برای حفظ حریم خصوصی، عملیات قرارداد و بازار فقط در گفت‌وگوی خصوصی ربات قابل انجام است.')

 @dp.callback_query(F.message.chat.type != 'private')
 async def reject_group_callbacks(c: CallbackQuery):
  await c.answer('🔒 این عملیات فقط در گفت‌وگوی خصوصی ربات قابل انجام است.', show_alert=True)

 @dp.message(Command('cancel'))
 async def cancel_flow(m: Message, state: FSMContext):
  await state.clear()
  await safe_answer(m, pe('✅ عملیات جاری لغو شد.'), reply_markup=main_kb(owner(m.from_user.id)))

 @dp.message(Command('testchannel'))
 async def testchannel_command(m: Message):
  await test_channel_for_owner(m)

 @dp.message(Command('outboxstatus'))
 async def outbox_status(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  counts = {row['status']: row['n'] for row in q('SELECT status,COUNT(*) n FROM notification_outbox GROUP BY status')}
  text = '📨 <b>وضعیت اعلان‌ها</b>\n' + '\n'.join(
   f'{label}: {counts.get(key, 0)}' for key, label in (
    ('pending','در انتظار ارسال'), ('sending','در حال ارسال'), ('sent','ارسال‌شده'), ('failed','ناموفق نهایی'), ('cancelled','لغوشده به‌دلیل تغییر دسترسی')
   )
  )
  await safe_answer(m, pe(text))

 @dp.message(Command('retryoutbox'))
 async def retry_outbox(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  count = q("UPDATE notification_outbox SET status='pending',attempts=0,next_attempt_at=CURRENT_TIMESTAMP,last_error=NULL WHERE status='failed'")
  await safe_answer(m, pe(f'✅ {count} اعلان ناموفق دوباره در صف ارسال قرار گرفت.'))

 @dp.errors()
 async def on_error(event):
  exc = event.exception
  logging.error('Unhandled Telegram update error: %s', exc, exc_info=(type(exc), exc, exc.__traceback__))
  return True
 def _custom_emoji_rejected(exc):
  message = str(exc).casefold()
  return any(term in message for term in (
   'custom emoji', 'custom_emoji', 'premium emoji', 'emoji entity',
   'custom emoji entities are not allowed', 'unsupported start tag "tg-emoji"'
  ))

 async def safe_answer(message, text, **kwargs):
  """Send text and keyboards with automatic Premium-icon Unicode fallback."""
  global BOT_CUSTOM_EMOJI_STATE, BUTTON_CUSTOM_EMOJI_STATE
  rendered = pe(text)
  if BOT_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  reply_markup = kwargs.get('reply_markup')
  if BUTTON_CUSTOM_EMOJI_STATE is False and _markup_has_custom_icons(reply_markup):
   kwargs['reply_markup'] = _markup_with_fallback_icons(reply_markup)
   reply_markup = kwargs['reply_markup']
  try:
   return await message.answer(rendered, **kwargs)
  except TelegramBadRequest as exc:
   retry_kwargs = dict(kwargs)
   if _markup_has_custom_icons(reply_markup) and (_button_feature_rejected(exc) or _custom_emoji_rejected(exc)):
    BUTTON_CUSTOM_EMOJI_STATE = False
    retry_kwargs['reply_markup'] = _markup_with_fallback_icons(reply_markup)
    logging.warning('Telegram rejected Premium keyboard icons; retrying with Unicode icons: %s', exc)
   if '<tg-emoji' in rendered and _custom_emoji_rejected(exc):
    BOT_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    result = await message.answer(fallback_html, **retry_kwargs)
    logging.warning('Message sent with standard-emoji fallback: %s', exc)
    return result
   except TelegramBadRequest as second_exc:
    # Older Bot API servers may also reject button styling; remove style as a final compatibility step.
    if _markup_has_custom_icons(retry_kwargs.get('reply_markup')):
     retry_kwargs['reply_markup'] = _markup_with_fallback_icons(retry_kwargs['reply_markup'], drop_styles=True)
    elif _button_feature_rejected(second_exc):
     retry_kwargs['reply_markup'] = _markup_with_fallback_icons(reply_markup, drop_styles=True)
    fallback_text = plain_text_from_html(fallback_html)
    retry_kwargs['parse_mode'] = None
    try:
     return await message.answer(fallback_text, **retry_kwargs)
    except Exception:
     logging.exception('Could not send message even with plain-text/keyboard fallback')
     return None
   except Exception:
    logging.exception('Could not send message with standard-emoji fallback')
    return None
  except Exception:
   logging.exception('Telegram message delivery failed for chat %s', getattr(getattr(message, 'chat', None), 'id', None))
   return None

 async def send(uid, text, markup=None):
  global BOT_CUSTOM_EMOJI_STATE, BUTTON_CUSTOM_EMOJI_STATE
  rendered = pe(text)
  if BOT_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  if BUTTON_CUSTOM_EMOJI_STATE is False and _markup_has_custom_icons(markup):
   markup = _markup_with_fallback_icons(markup)
  try:
   await bot.send_message(uid, rendered, reply_markup=markup)
   return True
  except TelegramBadRequest as exc:
   retry_markup = markup
   if _markup_has_custom_icons(markup) and (_button_feature_rejected(exc) or _custom_emoji_rejected(exc)):
    BUTTON_CUSTOM_EMOJI_STATE = False
    retry_markup = _markup_with_fallback_icons(markup)
    logging.warning('Telegram rejected Premium keyboard icons for %s; using Unicode fallback: %s', uid, exc)
   if '<tg-emoji' in rendered and _custom_emoji_rejected(exc):
    BOT_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    await bot.send_message(uid, fallback_html, reply_markup=retry_markup)
    logging.warning('Sent standard-emoji fallback to Telegram user %s: %s', uid, exc)
    return True
   except TelegramBadRequest as second_exc:
    if _button_feature_rejected(second_exc):
     retry_markup = _markup_with_fallback_icons(retry_markup or markup, drop_styles=True)
    fallback_text = plain_text_from_html(fallback_html)
    try:
     await bot.send_message(uid, fallback_text, reply_markup=retry_markup, parse_mode=None)
     logging.warning('Sent plain-text/keyboard fallback to Telegram user %s', uid)
     return True
    except Exception:
     logging.exception('Fallback send failed for Telegram user %s', uid)
     return False
   except Exception:
    logging.exception('Fallback send failed for Telegram user %s', uid)
    return False
  except Exception:
   logging.exception('Failed to send Telegram message to %s', uid)
   return False

 async def _channel_direct(text):
  global CHANNEL_CUSTOM_EMOJI_STATE
  if not CHANNEL:
   logging.error('CHANNEL_ID is empty; channel announcement skipped')
   return None
  rendered = pe(text)
  if CHANNEL_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  try:
   return await bot.send_message(CHANNEL, rendered)
  except TelegramBadRequest as exc:
   if '<tg-emoji' in rendered and _custom_emoji_rejected(exc):
    CHANNEL_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    message = await bot.send_message(CHANNEL, fallback_html)
    logging.warning('Channel post delivered with standard emoji fallback: %s', exc)
    return message
   except TelegramBadRequest:
    try:
     return await bot.send_message(CHANNEL, plain_text_from_html(fallback_html), parse_mode=None)
    except Exception:
     logging.exception('Channel post failed after all formatting fallbacks')
     return None
   except Exception:
    logging.exception('Channel post fallback failed')
    return None
  except Exception:
   logging.exception('Channel post failed. Check CHANNEL_ID and bot Post Messages permission.')
   return None

 async def _process_outbox_id(outbox_id):
  claimed = q("UPDATE notification_outbox SET status='sending',next_attempt_at=datetime('now','+5 minutes') WHERE id=? AND status='pending' AND next_attempt_at<=CURRENT_TIMESTAMP", (outbox_id,))
  if claimed != 1:
   return False
  row = q('SELECT * FROM notification_outbox WHERE id=? AND status=\'sending\'', (outbox_id,), True)
  if not row:
   return False
  if row['target_type'] == 'chat':
   try:
    target_uid = int(row['target_id'])
   except (TypeError, ValueError):
    target_uid = 0
   if row['related_team_id'] is not None:
    still_authorized = bool(q(
     'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
     'WHERE tm.team_id=? AND tm.tg=? AND t.active=1',
     (row['related_team_id'], target_uid), True
    ))
   else:
    still_authorized = owner(target_uid) or bool(q(
     'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=? AND t.active=1',
     (target_uid,), True
    ))
   if not still_authorized:
    q("UPDATE notification_outbox SET status='cancelled',sent_at=CURRENT_TIMESTAMP,last_error='Recipient no longer has active access' WHERE id=? AND status='sending'", (outbox_id,))
    return True
  try:
   if row['target_type'] == 'channel':
    if row['related_listing_id']:
     listing_state = q('SELECT status FROM player_listings WHERE id=?', (row['related_listing_id'],), True)
     if not listing_state or listing_state['status'] != 'active':
      q("UPDATE notification_outbox SET status='sent',sent_at=CURRENT_TIMESTAMP,last_error='Skipped stale listing announcement' WHERE id=?", (outbox_id,))
      return True
    sent_message = await _channel_direct(row['body'])
    success = sent_message is not None
   else:
    markup = None
    if row['markup_json']:
     try:
      markup = InlineKeyboardMarkup.model_validate_json(row['markup_json'])
     except Exception:
      logging.exception('Invalid persisted keyboard in outbox row %s', outbox_id)
    success = await send(int(row['target_id']), row['body'], markup)
    sent_message = None
   if success:
    q("UPDATE notification_outbox SET status='sent',sent_at=CURRENT_TIMESTAMP,last_error=NULL WHERE id=? AND status='sending'", (outbox_id,))
    if sent_message and row['related_listing_id']:
     q('UPDATE player_listings SET channel_chat_id=?,channel_message_id=? WHERE id=?',
       (str(sent_message.chat.id), sent_message.message_id, row['related_listing_id']))
    return True
   attempts = int(row['attempts'] or 0) + 1
   delay = min(3600, 15 * (2 ** min(attempts, 8)))
   status = 'failed' if attempts >= 12 else 'pending'
   q('UPDATE notification_outbox SET attempts=?,status=?,last_error=?,next_attempt_at=datetime(\'now\',?) WHERE id=?',
     (attempts, status, 'Delivery failed; see application log', f'+{delay} seconds', outbox_id))
   return False
  except Exception as exc:
   logging.exception('Outbox delivery failed for row %s', outbox_id)
   attempts = int(row['attempts'] or 0) + 1
   delay = min(3600, 15 * (2 ** min(attempts, 8)))
   status = 'failed' if attempts >= 12 else 'pending'
   q('UPDATE notification_outbox SET attempts=?,status=?,last_error=?,next_attempt_at=datetime(\'now\',?) WHERE id=?',
     (attempts, status, str(exc)[:500], f'+{delay} seconds', outbox_id))
   return False

 async def _enqueue_and_try(target_type, target_id, text, related_listing_id=None):
  try:
   row_id = store.enqueue(target_type, str(target_id), text, related_listing_id)
  except Exception:
   logging.exception('Could not persist notification in outbox')
   return False
  return await _process_outbox_id(row_id)

 async def send_queued(uid, text, markup=None, related_team_id=None):
  try:
   markup_json = markup.model_dump_json() if markup is not None else None
   row_id = store.enqueue(
    'chat', uid, text, markup_json=markup_json, related_team_id=related_team_id
   )
   return await _process_outbox_id(row_id)
  except Exception:
   logging.exception('Could not queue notification for Telegram user %s', uid)
   return False

 async def send_team(team_id, text, markup=None):
  # Each manager notification is persisted before attempting Telegram delivery.
  ids = manager_ids(team_id)
  if not ids:
   logging.error('Team %s has no active managers; notification not queued', team_id)
   return 0
  queued = 0
  for manager_id in ids:
   try:
    markup_json = markup.model_dump_json() if markup is not None else None
    row_id = store.enqueue(
     'chat', manager_id, text, markup_json=markup_json, related_team_id=team_id
    )
    queued += 1
    await _process_outbox_id(row_id)
   except Exception:
    logging.exception('Could not queue manager notification for %s', manager_id)
  return queued

 async def channel(text, related_listing_id=None):
  if not CHANNEL:
   logging.error('CHANNEL_ID is empty; channel announcement skipped')
   return False
  ok = await _enqueue_and_try('channel', CHANNEL, text, related_listing_id)
  if not ok:
   logging.warning('Channel announcement is persisted in outbox and will be retried')
  return ok

 async def outbox_worker():
  while True:
   try:
    rows = q("SELECT id FROM notification_outbox WHERE status='pending' AND next_attempt_at<=CURRENT_TIMESTAMP ORDER BY id LIMIT 20")
    for row in rows:
     await _process_outbox_id(row['id'])
   except asyncio.CancelledError:
    raise
   except Exception:
    logging.exception('Notification outbox worker failed')
   await asyncio.sleep(10)

 async def edit_listing_channel(listing, status_label):
  message_id = listing['channel_message_id'] if 'channel_message_id' in listing.keys() else None
  chat_id = listing['channel_chat_id'] if 'channel_chat_id' in listing.keys() else None
  status_text = f"ℹ️ <b>وضعیت آگهی #{listing['id']}</b>\nبازیکن: {html_escape(listing['player'])}\nوضعیت: {status_label}"
  if message_id and chat_id:
   try:
    await bot.edit_message_text(status_text, chat_id=int(chat_id) if str(chat_id).lstrip('-').isdigit() else chat_id, message_id=message_id)
    return True
   except Exception:
    logging.exception('Could not edit channel listing post %s; publishing a correction instead', listing['id'])
  await channel(status_text)
  return False
 async def verify_channel_access():
  if not CHANNEL:
   logging.warning('CHANNEL_ID is not configured. Channel announcements are disabled.')
   return
  try:
   chat = await bot.get_chat(CHANNEL)
   me = await bot.get_me()
   member = await bot.get_chat_member(chat.id, me.id)
   logging.info('Configured channel resolved: id=%s title=%s bot_status=%s', chat.id, chat.title, member.status)
   if member.status not in ('administrator', 'creator'):
    logging.error('Bot is not an administrator in channel %s (status=%s). Promote it to administrator.', chat.id, member.status)
   elif getattr(member, 'can_post_messages', True) is False:
    logging.error('Bot is an administrator but can_post_messages is disabled for channel %s.', chat.id)
  except Exception:
   logging.exception('Could not verify CHANNEL_ID=%s. Use the channel numeric ID (usually -100...) or @publicchannel, and add the bot as administrator with Post Messages permission.', CHANNEL)

 async def test_channel_for_owner(message: Message):
  if not owner(message.from_user.id):
   return await message.answer('⛔️ این دستور فقط برای مالک ربات است.')
  ok = await channel('✅ <b>تست اتصال کانال</b>\nاگر این پیام را می‌بینید، ارسال پیام کانال فعال است.')
  if ok:
   await message.answer('✅ پیام آزمایشی با موفقیت به کانال ارسال شد.')
  else:
   await message.answer('❌ ارسال پیام به کانال ناموفق بود. لاگ Render را بررسی کنید؛ معمولاً شناسه کانال یا دسترسی ادمین بات مشکل دارد.')
 async def show_marketplace(message: Message, offset=0, edit=False):
  buyer_team = team(message.from_user.id)
  if not allowed(message.from_user.id):
   return await safe_answer(message, pe('⛔ دسترسی شما در سامانه ثبت نشده است.'))
  page_size = 6
  total = q("SELECT COUNT(*) n FROM player_listings l JOIN teams t ON t.id=l.seller_team WHERE l.status='active' AND t.active=1", one=True)['n']
  offset = max(0, min(int(offset), max(0, ((total - 1) // page_size) * page_size)))
  listings = q(
   "SELECT l.*, t.name seller_name FROM player_listings l JOIN teams t ON t.id=l.seller_team "
   "WHERE l.status='active' AND t.active=1 ORDER BY l.id DESC LIMIT ? OFFSET ?",
   (page_size, offset)
  )
  if not listings:
   text = '🏷️ در حال حاضر هیچ بازیکنی برای فروش ثبت نشده است.'
   if edit:
    try: await message.edit_text(text, reply_markup=None)
    except Exception: await safe_answer(message, text)
   else:
    await safe_answer(message, text)
   return
  blocks=[]
  rows=[]
  for listing in listings:
   player_name = html_escape(listing['player'])
   team_name = team_display(listing['seller_name'])
   blocks.append(
    f"🏷️ <b>آگهی فروش #{listing['id']}</b>\n⚽ بازیکن: {player_name}\n"
    f"🏟️ تیم فروشنده: {team_name}\n💵 قیمت پیشنهادی: {listing['price']:,} کا"
   )
   if buyer_team and buyer_team['id'] == listing['seller_team']:
    rows.append([inline_button(f"🗑️ حذف آگهی #{listing['id']}", callback_data=f"market:remove:{listing['id']}", style='danger')])
   elif buyer_team:
    rows.append([inline_button(f"🤝 درخواست خرید #{listing['id']}", callback_data=f"market:buy:{listing['id']}", style='success')])
  pages=[]
  if offset > 0:
   pages.append(inline_button('⬅️ قبلی', callback_data=f'market:page:{max(0, offset-page_size)}', style='primary'))
  if offset + page_size < total:
   pages.append(inline_button('بعدی ➡️', callback_data=f'market:page:{offset+page_size}', style='primary'))
  if pages:
   rows.append(pages)
  markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
  text = '🏷️ <b>بازیکنان موجود در بازار فروش</b>\n\n' + '\n\n──────────\n\n'.join(blocks) + f"\n\nصفحه {offset//page_size+1} از {max(1,(total+page_size-1)//page_size)}"
  if edit:
   try:
    await message.edit_text(pe(text), reply_markup=markup)
   except TelegramBadRequest:
    await safe_answer(message, text, reply_markup=markup)
  else:
   await safe_answer(message, text, reply_markup=markup)

 async def toturn(i):
  x = deal(i)
  if not x:
   logging.error('Cannot notify deal %s because it no longer exists', i)
   return
  markup = InlineKeyboardMarkup(inline_keyboard=[
   [inline_button('✅ تأیید قرارداد', callback_data=f'deal:accept:{i}', style='success')],
   [inline_button('✏️ ویرایش مبلغ', callback_data=f'deal:edit:{i}', style='primary'), inline_button('🤝 پیشنهاد طاق', callback_data=f'deal:swap:{i}', style='primary')],
   [inline_button('❌ لغو قرارداد', callback_data=f'deal:cancel:{i}', style='danger')],
  ])
  text = '📩 پیشنهاد قرارداد برای بررسی شماست!\n\n' + form(x)
  if x['turn_team']:
   delivered = await send_team(x['turn_team'], text, markup)
   if delivered == 0 and x['turn']:
    target_team = x['turn_team'] if q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (x['turn_team'], x['turn']), True) else None
    await send_queued(x['turn'], text, markup, related_team_id=target_team)
  elif x['turn']:
   target_team = x['turn_team'] if x['turn_team'] and q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (x['turn_team'], x['turn']), True) else None
   await send_queued(x['turn'], text, markup, related_team_id=target_team)

 @dp.message(CommandStart())
 async def start(m: Message, state: FSMContext):
  s=state
  await s.clear()
  uid=m.from_user.id
  if not allowed(uid) and m.from_user.username:
   pending=q('SELECT name FROM pending_teams WHERE lower(username)=lower(?)',(m.from_user.username,),True)
   if pending:
    try:
     store.add_team_with_manager(pending['name'], uid)
     q('DELETE FROM pending_teams WHERE lower(username)=lower(?)', (m.from_user.username,))
     await safe_answer(m, pe(f'✅ ثبت‌نام شما به‌عنوان مدیر تیم «{team_display(pending["name"])}» تکمیل شد.\n⚽ اکنون می‌توانید قراردادهای تیم خود را ثبت و پیگیری کنید.'), reply_markup=main_kb(False))
    except (sqlite3.IntegrityError, ValueError) as exc:
     logging.warning('Pending manager registration rejected for %s: %s', uid, exc)
     await safe_answer(m, pe('⚠️ ثبت خودکار انجام نشد؛ این حساب قبلاً به تیم دیگری متصل است یا نام تیم تکراری است. با مالک ربات تماس بگیرید.'), reply_markup=main_kb(False))
    return
  if not allowed(uid): return await safe_answer(m, pe('⛔️ دسترسی شما در سامانه ثبت نشده است. لطفاً برای بررسی و دریافت دسترسی با مالک ربات تماس بگیرید.'),reply_markup=main_kb(False))
  await safe_answer(m, pe('⚽ به بازار نقل‌وانتقالات خوش آمدید.\nلطفاً یکی از گزینه‌های موجود در منوی ربات را انتخاب فرمایید.'),reply_markup=main_kb(owner(uid)))
 
 def _write_team_emoji_id(team_name: str, emoji_id: str):
  """Persist an explicitly verified team->custom-emoji mapping in SQLite."""
  d.execute(
   'INSERT INTO team_emoji_overrides(team_name,emoji_id,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) '
   'ON CONFLICT(team_name) DO UPDATE SET emoji_id=excluded.emoji_id,updated_at=CURRENT_TIMESTAMP',
   (team_name, str(emoji_id))
  )
  d.commit()
  TEAM_LOGOS[team_name] = str(emoji_id)
  CUSTOM_ICON_FALLBACKS.clear()
  CUSTOM_ICON_FALLBACKS.update(_custom_icon_fallbacks())

 async def _fetch_team_emoji_metadata():
  """Query Telegram for metadata; the returned sticker preview is the visual source of truth."""
  ids = list(dict.fromkeys(str(value) for value in TEAM_LOGOS.values()))
  found = {}
  failed = []
  for start in range(0, len(ids), 50):
   batch = ids[start:start + 50]
   try:
    stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=batch)
    for sticker in stickers:
     sticker_id = str(getattr(sticker, 'custom_emoji_id', '') or '')
     if sticker_id:
      found[sticker_id] = sticker
   except Exception as batch_error:
    logging.warning('Could not inspect custom-emoji batch (%s): %s', len(batch), batch_error)
    # Retry one-by-one only for a failed batch so one bad ID does not hide all valid IDs.
    for sticker_id in batch:
     try:
      stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=[sticker_id])
      for sticker in stickers:
       actual_id = str(getattr(sticker, 'custom_emoji_id', '') or '')
       if actual_id:
        found[actual_id] = sticker
     except Exception as one_error:
      failed.append((sticker_id, str(one_error)))
  return found, failed

 @dp.message(Command('teamemojis'))
 async def team_emoji_preview(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  metadata, failed = await _fetch_team_emoji_metadata()
  file_owners = {}
  for team_name, emoji_id in TEAM_LOGOS.items():
   sticker = metadata.get(str(emoji_id))
   file_unique_id = str(getattr(sticker, 'file_unique_id', '') or '') if sticker else ''
   if file_unique_id:
    file_owners.setdefault(file_unique_id, []).append(team_name)
  priority = ['بایرن مونیخ', 'دورتموند', 'بایرلورکوزن', 'کلن', 'فرانکفورت',
              'منچسترسیتی', 'لیورپول', 'منچستریونایتد']
  names = priority + [name for name in TEAM_LOGOS if name not in priority]
  lines = [
   '🧩 <b>بازبینی زنده لوگوهای Premium تیم‌ها</b>',
   'آیکون کنار نام، همان شناسه‌ای است که تلگرام برای آن تیم برمی‌گرداند. نام مجموعه و ایموجی پایه نیز از API خوانده می‌شود.',
  ]
  for name in names:
   emoji_id = str(TEAM_LOGOS.get(name) or '')
   sticker = metadata.get(emoji_id)
   if sticker is None:
    metadata_text = '⚠️ شناسه از API تأیید نشد'
   else:
    sticker_type = str(getattr(sticker, 'type', '') or 'نامشخص')
    base_emoji = html_escape(str(getattr(sticker, 'emoji', '') or 'ثبت نشده'))
    set_name = html_escape(str(getattr(sticker, 'set_name', '') or 'بدون نام مجموعه'))
    metadata_text = f'نوع: <code>{html_escape(sticker_type)}</code> | ایموجی پایه: {base_emoji} | مجموعه: <code>{set_name}</code>'
    unique = str(getattr(sticker, 'file_unique_id', '') or '')
    duplicates = [other for other in file_owners.get(unique, []) if other != name] if unique else []
    if duplicates:
     metadata_text += ' | ⚠️ تصویر یکسان با: ' + html_escape('، '.join(duplicates))
   lines.append(f'{team_display(name)} <code>{emoji_id}</code>\n<blockquote>{metadata_text}</blockquote>')
  if failed:
   lines.append('\n⚠️ تعدادی شناسه در API قابل دریافت نبودند؛ جزئیات در لاگ Render ثبت شده است.')
  chunks = []
  current = []
  current_size = 0
  for line in lines:
   if current and current_size + len(line) + 1 > 3300:
    chunks.append('\n'.join(current))
    current, current_size = [], 0
   current.append(line)
   current_size += len(line) + 1
  if current:
   chunks.append('\n'.join(current))
  for chunk in chunks:
   await safe_answer(m, chunk)

 @dp.message(Command('teamemoji_set'))
 async def set_team_emoji(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  match = re.match(r'^/teamemoji_set(?:@\w+)?\s+(.+?)\s*\|\s*(\d{5,})\s*$', m.text or '', flags=re.IGNORECASE)
  if not match:
   return await safe_answer(m, 'فرمت صحیح:\n<code>/teamemoji_set نام تیم | شناسه</code>\nشناسه را از پیش‌نمایش یا پیام حاوی Premium Emoji کپی کنید؛ عدد نمونه وارد نکنید.')
  requested_name, new_id = match.group(1).strip(), match.group(2)
  wanted = _team_match_key(requested_name)
  team_name = next((name for name in TEAM_LOGOS if _team_match_key(name) == wanted), None)
  if not team_name:
   return await safe_answer(m, pe('❌ نام تیم در تنظیمات پیدا نشد. نام را دقیقاً از فهرست تیم‌ها وارد کنید.'))
  duplicate_owner = next((name for name, current_id in TEAM_LOGOS.items()
                          if str(current_id) == new_id and name != team_name), None)
  if duplicate_owner:
   return await safe_answer(m, pe(f'⚠️ این شناسه هم‌اکنون به «{duplicate_owner}» اختصاص دارد. برای جلوگیری از لوگوی تکراری، ابتدا نگاشت قبلی را اصلاح کنید.'))
  try:
   stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=[new_id])
  except Exception as exc:
   logging.warning('Telegram rejected team emoji id %s: %s', new_id, exc)
   return await safe_answer(m, pe('❌ تلگرام این شناسه را تأیید نکرد. شناسه را از یک پیام حاوی همان Premium Emoji کپی کنید.'))
  sticker = next((item for item in stickers if str(getattr(item, 'custom_emoji_id', '')) == new_id), None)
  if sticker is None or str(getattr(sticker, 'type', '')) != 'custom_emoji':
   return await safe_answer(m, pe('❌ شناسه معتبر Premium Emoji برنگشت؛ تنظیمات تغییر نکرد.'))
  try:
   _write_team_emoji_id(team_name, new_id)
  except Exception:
   logging.exception('Could not persist team emoji mapping for %s', team_name)
   return await safe_answer(m, pe('❌ ذخیره تنظیمات انجام نشد؛ فایل premium_emojis.json را بررسی کنید.'))
  base_emoji = html_escape(str(getattr(sticker, 'emoji', '') or 'نامشخص'))
  set_name = html_escape(str(getattr(sticker, 'set_name', '') or 'بدون نام مجموعه'))
  await safe_answer(m, f'✅ لوگوی تیم «{team_display(team_name)}» به‌روزرسانی شد.\nشناسه: <code>{new_id}</code>\nایموجی پایه: {base_emoji}\nمجموعه: <code>{set_name}</code>')

 @dp.message(Command('teamemoji_show'))
 async def team_emoji_show(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  payload = re.sub(r'^/teamemoji_show(?:@\w+)?\s*', '', m.text or '', flags=re.IGNORECASE).strip()
  wanted = _team_match_key(payload)
  team_name = next((name for name in TEAM_LOGOS if _team_match_key(name) == wanted), None)
  if not team_name:
   return await safe_answer(m, 'نام تیم را بعد از دستور بنویسید. مثال: <code>/teamemoji_show بایرلورکوزن</code>')
  emoji_id = str(TEAM_LOGOS[team_name])
  try:
   stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=[emoji_id])
   sticker = next((item for item in stickers if str(getattr(item, 'custom_emoji_id', '')) == emoji_id), None)
   if sticker is None:
    return await safe_answer(m, pe(f'❌ شناسه لوگوی «{team_name}» از طرف تلگرام برنگشت. شناسه: {emoji_id}'))
   await safe_answer(m, f'<b>{html_escape(team_name)}</b>\nپیش‌نمایش داخل متن: {team_display(team_name)}\nشناسه: <code>{emoji_id}</code>\nمجموعه: <code>{html_escape(str(getattr(sticker, "set_name", "") or "بدون نام مجموعه"))}</code>')
   try:
    await bot.send_sticker(m.chat.id, sticker.file_id)
   except Exception as sticker_error:
    logging.info('Could not send custom emoji as standalone sticker for %s: %s', team_name, sticker_error)
    await safe_answer(m, pe('نمایش جداگانه استیکر توسط تلگرام پشتیبانی نشد؛ پیش‌نمایش داخل متن بالا را بررسی کنید.'))
  except Exception as exc:
   logging.warning('Could not preview team emoji %s (%s): %s', team_name, emoji_id, exc)
   await safe_answer(m, pe('❌ دریافت پیش‌نمایش از تلگرام ناموفق بود. جزئیات در لاگ Render ثبت شد.'))

 # --- Owner keyboard: team-logo manager + optional OpenAI vision audit ---
 AI_PENDING_LOGO_SUGGESTIONS = {}

 def _logo_manager_markup():
  return InlineKeyboardMarkup(inline_keyboard=[
   [inline_button('🤖 بررسی هوشمند همه لوگوها', 'teamlogo:ai', style='success')],
   [inline_button('🔎 نمایش فهرست و وضعیت شناسه‌ها', 'teamlogo:list', style='primary')],
   [inline_button('♻️ بازنشانی نگاشت لوگوها', 'teamlogo:reset:ask', style='danger')],
   [inline_button('ℹ️ راهنمای اتصال هوش مصنوعی', 'teamlogo:help', style='primary')],
  ])

 @dp.message(F.text.in_({'مدیریت لوگوها', '🧩 مدیریت لوگوها', '📰 مدیریت لوگوها'}))
 async def team_logo_manager_button(m: Message, state: FSMContext):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این بخش فقط برای مالک ربات است.'), reply_markup=main_kb(False))
  await state.clear()
  await safe_answer(m, pe('🧩 <b>مدیریت لوگوهای تیم‌ها</b>\nاز این بخش می‌توانی لوگوها را با هوش مصنوعی بررسی کنی و پیشنهادهای اصلاح را تأیید کنی.'), reply_markup=admin_kb())
  await safe_answer(m, 'یکی از عملیات زیر را انتخاب کن:', reply_markup=_logo_manager_markup())

 @dp.callback_query(F.data == 'teamlogo:reset:ask')
 async def team_logo_reset_ask(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  kb = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('بله، بازنشانی کن', 'teamlogo:reset:confirm', style='danger'),
   inline_button('انصراف', 'teamlogo:menu', style='primary')
  ]])
  await safe_answer(c.message,
   '⚠️ <b>بازنشانی لوگوها</b>\nهمه اصلاحات دستی ذخیره‌شده پاک می‌شوند و نگاشت‌ها از فایل اصلی premium_emojis.json بارگذاری می‌شوند. شناسه‌های داخل فایل تغییر نمی‌کنند. ادامه می‌دهی؟',
   reply_markup=kb)
  await c.answer()

 @dp.callback_query(F.data == 'teamlogo:reset:confirm')
 async def team_logo_reset_confirm(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  try:
   d.execute('DELETE FROM team_emoji_overrides')
   d.commit()
   _, fresh_logos, fresh_fallbacks = load_emoji_config(EMOJI_CONFIG_PATH)
   TEAM_LOGOS.clear()
   TEAM_LOGOS.update(fresh_logos)
   TEAM_LOGO_FALLBACKS.clear()
   TEAM_LOGO_FALLBACKS.update(fresh_fallbacks)
   CUSTOM_ICON_FALLBACKS.clear()
   CUSTOM_ICON_FALLBACKS.update(_custom_icon_fallbacks())
  except Exception:
   d.rollback()
   logging.exception('Could not reset team logo overrides')
   return await c.answer('بازنشانی انجام نشد؛ جزئیات در لاگ ثبت شد.', show_alert=True)
  await safe_answer(c.message,
   '✅ نگاشت‌های دستی پاک شد و لوگوها از فایل اصلی بارگذاری شدند. حالا «نمایش فهرست و وضعیت شناسه‌ها» یا «بررسی هوشمند همه لوگوها» را اجرا کن.',
   reply_markup=_logo_manager_markup())
  await c.answer('بازنشانی انجام شد.')

 @dp.callback_query(F.data == 'teamlogo:help')
 async def team_logo_ai_help(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  await safe_answer(c.message,
   'برای فعال‌کردن بررسی تصویری لوگوها، در Render این Environment Variable را اضافه کن:\n\n'
   '<code>OPENAI_API_KEY</code> = کلید API حساب OpenAI\n'
   '<code>OPENAI_VISION_MODEL</code> = gpt-4.1-mini (اختیاری)\n\n'
   'بات تصویر واقعی هر Premium Emoji را از تلگرام می‌گیرد و از مدل می‌خواهد باشگاه داخل تصویر را تشخیص دهد. '
   'هیچ تغییری خودکار ذخیره نمی‌شود؛ پیشنهادها را باید خودت تأیید کنی تا لوگوی اشتباه جایگزین نشود.')
  await c.answer()

 @dp.callback_query(F.data == 'teamlogo:list')
 async def team_logo_list_button(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  await c.answer('در حال دریافت وضعیت شناسه‌ها…')
  metadata, failed = await _fetch_team_emoji_metadata()
  lines = ['<b>وضعیت شناسه‌های Premium</b>']
  for name, emoji_id in TEAM_LOGOS.items():
   sticker = metadata.get(str(emoji_id))
   if sticker:
    lines.append(f'{team_display(name)} — <code>{emoji_id}</code> — {html_escape(str(getattr(sticker,"emoji","") or "بدون ایموجی پایه"))}')
   else:
    lines.append(f'⚠️ {html_escape(name)} — <code>{emoji_id}</code> — شناسه تأیید نشد')
  text = '\n'.join(lines)
  for start in range(0, len(text), 3300):
   await safe_answer(c.message, text[start:start+3300])

 async def _download_custom_emoji_image(sticker):
  """Return a data URL for a raster thumbnail/file suitable for vision models."""
  candidate = getattr(sticker, 'thumbnail', None) or sticker
  file_id = getattr(candidate, 'file_id', None)
  if not file_id:
   return None
  file_info = await bot.get_file(file_id)
  file_path = str(getattr(file_info, 'file_path', '') or '')
  ext = os.path.splitext(file_path)[1].lower()
  if ext not in {'.png', '.jpg', '.jpeg', '.webp', '.gif'}:
   # Animated/vector Telegram sticker formats (TGS/WEBM) need a raster thumbnail.
   return None
  buf = io.BytesIO()
  await bot.download_file(file_path, destination=buf)
  raw = buf.getvalue()
  if not raw or len(raw) > 8 * 1024 * 1024:
   return None
  mime = mimetypes.guess_type(file_path)[0] or 'image/webp'
  return f'data:{mime};base64,' + base64.b64encode(raw).decode('ascii')

 def _response_output_text(payload):
  if isinstance(payload, dict) and payload.get('output_text'):
   return payload['output_text']
  parts=[]
  for item in (payload.get('output') or []) if isinstance(payload, dict) else []:
   for content in item.get('content', []) if isinstance(item, dict) else []:
    if isinstance(content, dict) and content.get('type') in ('output_text','text'):
     parts.append(content.get('text',''))
  return '\n'.join(parts)

 async def _ask_openai_to_identify_logo_batch(batch):
  api_key = os.getenv('OPENAI_API_KEY', '').strip()
  if not api_key:
   raise RuntimeError('در Render متغیر OPENAI_API_KEY تنظیم نشده است.')
  model = os.getenv('OPENAI_VISION_MODEL', 'gpt-4.1-mini').strip() or 'gpt-4.1-mini'
  content = [{
   'type':'input_text',
   'text': ('این تصاویر لوگو/نشان باشگاه‌های فوتبال هستند. هر تصویر با شناسه candidate_id مشخص شده است. '
    'برای هر تصویر فقط نام باشگاهی را که واقعاً از روی نشان قابل تشخیص است مشخص کن. '
    'از پرچم کشور، رنگ غالب یا لیگ حدس نزن. اگر لوگو واضح نیست، identified_club را null و confidence را 0 بگذار. '
    'فقط JSON معتبر با ساختار {"results":[{"candidate_id":"...","identified_club":"نام باشگاه یا null",'
    '"confidence":0.0,"reason":"کوتاه"}]} برگردان. نام‌ها را از این فهرست انتخاب کن: ' + '، '.join(TEAM_LOGOS.keys()))
  }]
  for item in batch:
   content.append({'type':'input_text','text':f"candidate_id={item['id']} | configured_team={item['team']}"})
   content.append({'type':'input_image','image_url':item['data_url'],'detail':'high'})
  payload={'model':model,'input':[{'role':'user','content':content}], 'max_output_tokens':2500}
  timeout=aiohttp.ClientTimeout(total=90)
  async with aiohttp.ClientSession(timeout=timeout) as session:
   async with session.post('https://api.openai.com/v1/responses', headers={'Authorization':f'Bearer {api_key}','Content-Type':'application/json'}, json=payload) as response:
    body=await response.json(content_type=None)
    if response.status >= 400:
     detail=(body.get('error') or {}).get('message') or str(body)[:500]
     raise RuntimeError(f'خطای OpenAI ({response.status}): {detail}')
  text=_response_output_text(body).strip()
  text=re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.IGNORECASE)
  parsed=json.loads(text)
  results=parsed.get('results', []) if isinstance(parsed, dict) else []
  return results

 @dp.callback_query(F.data == 'teamlogo:ai')
 async def team_logo_ai_audit(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  if not os.getenv('OPENAI_API_KEY', '').strip():
   await c.answer('ابتدا OPENAI_API_KEY را در Environment رندر تنظیم کن.', show_alert=True)
   return
  await c.answer('بررسی هوشمند شروع شد؛ ممکن است چند دقیقه طول بکشد.')
  status = await safe_answer(c.message, '⏳ در حال دریافت تصاویر Premium Emoji از تلگرام و بررسی آن‌ها با هوش مصنوعی…')
  candidates=[]
  invalid=[]
  for team_name, emoji_id in TEAM_LOGOS.items():
   try:
    stickers=await bot.get_custom_emoji_stickers(custom_emoji_ids=[str(emoji_id)])
    sticker=next((x for x in stickers if str(getattr(x,'custom_emoji_id',''))==str(emoji_id)), None)
    if not sticker:
     invalid.append((team_name, 'شناسه از تلگرام برنگشت'))
     continue
    data_url=await _download_custom_emoji_image(sticker)
    if not data_url:
     invalid.append((team_name, 'فایل تصویر قابل تحلیل نیست؛ احتمالاً TGS/WEBM و بدون thumbnail تصویری است'))
     continue
    candidates.append({'id':str(emoji_id),'team':team_name,'data_url':data_url})
   except Exception as exc:
    logging.warning('Could not fetch logo image for %s: %s', team_name, exc)
    invalid.append((team_name, 'دریافت تصویر ناموفق'))
  suggestions=[]
  try:
   for start in range(0, len(candidates), 8):
    batch_result=await _ask_openai_to_identify_logo_batch(candidates[start:start+8])
    for result in batch_result:
     if not isinstance(result, dict):
      continue
     candidate_id=str(result.get('candidate_id') or '')
     configured=next((x for x in candidates if x['id']==candidate_id), None)
     identified=str(result.get('identified_club') or '').strip()
     try: confidence=float(result.get('confidence') or 0)
     except (TypeError,ValueError): confidence=0
     actual=next((name for name in TEAM_LOGOS if _team_match_key(name)==_team_match_key(identified)), None)
     if configured and actual and actual != configured['team'] and confidence >= 0.80:
      suggestions.append({'configured_team':configured['team'],'identified_team':actual,'emoji_id':candidate_id,'confidence':confidence,'reason':str(result.get('reason') or '')[:160]})
  except Exception as exc:
   logging.exception('AI team-logo audit failed')
   return await safe_answer(c.message, f'❌ بررسی هوشمند کامل نشد: {html_escape(str(exc))}\nتنظیمات و لوگوها تغییر نکردند.', reply_markup=_logo_manager_markup())

  if not suggestions:
   msg=f'✅ هوش مصنوعی {len(candidates)} تصویر قابل‌تحلیل را بررسی کرد و هیچ جابه‌جایی با اطمینان حداقل ۸۰٪ پیدا نکرد.'
   if invalid: msg += f'\n⚠️ {len(invalid)} لوگو به‌دلیل نوع فایل یا خطای دریافت قابل تحلیل نبودند.'
   return await safe_answer(c.message, msg, reply_markup=_logo_manager_markup())
  for index, suggestion in enumerate(suggestions):
   AI_PENDING_LOGO_SUGGESTIONS[f'{c.from_user.id}:{index}']=suggestion
  lines=['<b>پیشنهادهای هوش مصنوعی (هنوز ذخیره نشده‌اند)</b>']
  buttons=[]
  for index, suggestion in enumerate(suggestions):
   lines.append(f"شناسه متعلق به <b>{html_escape(suggestion['identified_team'])}</b> تشخیص داده شد، اما فعلاً برای <b>{html_escape(suggestion['configured_team'])}</b> ثبت شده است. اطمینان: {suggestion['confidence']:.0%}")
   buttons.append([inline_button(f"تأیید: {suggestion['identified_team']} ← {suggestion['configured_team']}", f'teamlogo:apply:{index}', style='success')])
  buttons.append([inline_button('بازگشت به مدیریت لوگوها','teamlogo:menu',style='primary')])
  await safe_answer(c.message, '\n\n'.join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
  if invalid:
   await safe_answer(c.message, 'مواردی که تصویرشان قابل تحلیل نبود: ' + '، '.join(name for name,_ in invalid))

 @dp.callback_query(F.data.startswith('teamlogo:apply:'))
 async def team_logo_apply_ai_suggestion(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('فقط مالک ربات مجاز است.', show_alert=True)
  try: index=int(c.data.rsplit(':',1)[1])
  except ValueError: return await c.answer('درخواست نامعتبر است.',show_alert=True)
  suggestion=AI_PENDING_LOGO_SUGGESTIONS.get(f'{c.from_user.id}:{index}')
  if not suggestion: return await c.answer('این پیشنهاد منقضی شده است؛ بررسی را دوباره اجرا کن.',show_alert=True)
  # Move the ID only after explicit owner approval and only if it is not assigned elsewhere.
  source=suggestion['configured_team']; target=suggestion['identified_team']; emoji_id=suggestion['emoji_id']
  if str(TEAM_LOGOS.get(source)) != emoji_id:
   return await c.answer('نگاشت از زمان بررسی تغییر کرده؛ برای امنیت دوباره بررسی کن.',show_alert=True)
  try:
   old_source_id = str(TEAM_LOGOS.get(source) or '')
   old_target_id = str(TEAM_LOGOS.get(target) or '')
   if not old_source_id or not old_target_id:
    return await c.answer('یکی از دو تیم شناسه فعلی ندارد؛ اصلاح دستی لازم است.', show_alert=True)
   # A confirmed mismatch is treated as an atomic pairwise swap.
   d.execute('BEGIN IMMEDIATE')
   try:
    d.execute('INSERT INTO team_emoji_overrides(team_name,emoji_id,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(team_name) DO UPDATE SET emoji_id=excluded.emoji_id,updated_at=CURRENT_TIMESTAMP', (source, old_target_id))
    d.execute('INSERT INTO team_emoji_overrides(team_name,emoji_id,updated_at) VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(team_name) DO UPDATE SET emoji_id=excluded.emoji_id,updated_at=CURRENT_TIMESTAMP', (target, old_source_id))
    d.commit()
   except Exception:
    d.rollback()
    raise
   TEAM_LOGOS[source] = old_target_id
   TEAM_LOGOS[target] = old_source_id
   CUSTOM_ICON_FALLBACKS.clear()
   CUSTOM_ICON_FALLBACKS.update(_custom_icon_fallbacks())
  except Exception:
   logging.exception('Could not apply AI logo suggestion')
   return await c.answer('ذخیره تغییر انجام نشد.',show_alert=True)
  AI_PENDING_LOGO_SUGGESTIONS.pop(f'{c.from_user.id}:{index}',None)
  await safe_answer(c.message, f'✅ لوگوهای «{html_escape(source)}» و «{html_escape(target)}» به‌صورت اتمیک جابه‌جا شدند.\nشناسه {emoji_id} اکنون برای «{html_escape(target)}» ثبت شده است.')
  await c.answer('تغییر ذخیره شد.')

 @dp.callback_query(F.data == 'teamlogo:menu')
 async def team_logo_menu_back(c: CallbackQuery):
  if not owner(c.from_user.id): return await c.answer('فقط مالک ربات مجاز است.',show_alert=True)
  await safe_answer(c.message, '🧩 مدیریت لوگوهای تیم‌ها', reply_markup=_logo_manager_markup())
  await c.answer()

 @dp.message(Command('admin'))
 async def admin_command(m: Message, state: FSMContext):
  s=state
  await s.clear()
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ شما مجاز به دسترسی به پنل مدیریت نیستید. این بخش صرفاً برای مالکین ربات در دسترس است.'),reply_markup=main_kb(False))
  await safe_answer(m, pe('👑 پنل مدیریت\n📌 لطفاً یکی از گزینه‌های صفحه‌کلید را انتخاب فرمایید.'),reply_markup=admin_kb())

 @dp.message(F.text.in_({'پنل مدیریت', '👑 پنل مدیریت'}))
 async def owner_panel_button(m: Message, state: FSMContext):
  await state.clear()
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به پنل مدیریت ندارید.'))
  await safe_answer(m, pe('👑 پنل مدیریت ربات'), reply_markup=admin_kb())

 @dp.message(F.text=='🚀 شروع')
 async def menu_start(m: Message):
  if not allowed(m.from_user.id): return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽ 📌 لطفاً عملیات موردنظر را از فهرست زیر انتخاب فرمایید.'),reply_markup=main_kb(owner(m.from_user.id)))

 @dp.message(F.text.in_({'آمار', '📊 آمار'}))
 async def menu_stats(m: Message):
  if not allowed(m.from_user.id): return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe(f"📊 تیم‌ها: {q('SELECT COUNT(*) n FROM teams WHERE active=1',one=True)['n']}\n🤝 قراردادهای نهایی: {q('SELECT COUNT(*) n FROM deals WHERE status=\"completed\"',one=True)['n']}"))

 @dp.message(F.text.in_({'فروش بازیکن', 'فروش بازیکن تیم', 'Sell Team Player'}))
 @dp.message(Command('sellplayer'))
 async def sell_player_start(m: Message, state: FSMContext):
  seller = team(m.from_user.id)
  if not seller:
   return await safe_answer(m, pe('⛔️ فقط مدیران تیم‌های ثبت‌شده می‌توانند بازیکن برای فروش ثبت کنند.'))
  await state.clear()
  await state.update_data(seller_team=seller['id'])
  await state.set_state(S.sale_player)
  await safe_answer(m, pe('⚽ نام بازیکن را وارد کنید. مالکیت این نام هنگام ثبت آگهی برای تیم شما ثبت می‌شود و انتقال فقط با تأیید مدیران انجام خواهد شد.\nبرای لغو عملیات /cancel را بفرستید.'))

 @dp.message(S.sale_player)
 async def sale_player_name(m: Message, state: FSMContext):
  if (m.text or '').strip() == '/cancel':
   await state.clear()
   return await safe_answer(m, pe('✅ ثبت آگهی لغو شد.'), reply_markup=main_kb())
  name = (m.text or '').strip()
  if not name or len(name) > 100 or '\n' in name:
   return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه و در یک خط باشد.'))
  key = player_key(name)
  data = await state.get_data()
  seller_team = data.get('seller_team')
  seller = q('SELECT id FROM teams WHERE id=? AND active=1', (seller_team,), True)
  if not seller or not q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (seller_team, m.from_user.id), True):
   await state.clear()
   return await safe_answer(m, pe('⛔️ دسترسی فروش این بازیکن برای حساب شما تأیید نشد.'), reply_markup=main_kb())
  current_owner = q('SELECT team_id FROM player_ownership WHERE player_key=?', (key,), True)
  if current_owner and current_owner['team_id'] != seller_team:
   return await safe_answer(m, pe('⛔️ این نام بازیکن در سامانه به تیم دیگری تعلق دارد.'))
  active_listing = q("SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (key,), True)
  if active_listing:
   return await safe_answer(m, pe(f'⚠️ این بازیکن هم‌اکنون در آگهی شماره {active_listing["id"]} برای فروش یا در انتظار خرید است.'))
  await state.update_data(sale_player=name, sale_player_key=key)
  await state.set_state(S.sale_price)
  await safe_answer(m, pe('💵 قیمت فروش را به عدد وارد کنید (به کا). برای نمونه: 15000'))

 @dp.message(S.sale_price)
 async def sale_player_price(m: Message, state: FSMContext):
  data = await state.get_data()
  if (m.text or '').strip() == '/cancel':
   await state.clear()
   return await safe_answer(m, pe('✅ ثبت آگهی لغو شد.'), reply_markup=main_kb())
  try:
   price = parse_bounded_int(m.text, minimum=1, maximum=10**12)
  except ValueError:
   return await safe_answer(m, pe('⚠️ قیمت باید عددی مثبت و حداکثر ۱۲ رقم باشد.'))
  seller_team = data.get('seller_team')
  name = data.get('sale_player')
  seller = q('SELECT id,name FROM teams WHERE id=? AND active=1', (seller_team,), True)
  if not seller or not name or not q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (seller_team, m.from_user.id), True):
   await state.clear()
   return await safe_answer(m, pe('⛔️ اطلاعات فروش معتبر نیست یا دسترسی شما تغییر کرده است.'), reply_markup=main_kb())
  try:
   listing_id = store.create_listing(name, seller_team, price, m.from_user.id)
  except ValueError as exc:
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'))
  except Exception:
   logging.exception('Failed to create player listing')
   return await safe_answer(m, pe('⚠️ هنگام ثبت آگهی خطایی رخ داد؛ لطفاً دوباره تلاش کنید.'))
  await state.clear()
  await safe_answer(m, pe(f'✅ بازیکن «{html_escape(name)}» با قیمت {price:,} کا در بازار فروش ثبت شد.\nشماره آگهی: #{listing_id}'), reply_markup=main_kb(owner(m.from_user.id)))
  await channel(
   f'🟢 <b>بازیکن جدید برای فروش</b>\n\n⚽ بازیکن: {html_escape(name)}\n'
   f'🏟️ تیم فروشنده: {team_display(seller["name"])}\n💵 قیمت پیشنهادی: {price:,} کا\n🏷️ آگهی: #{listing_id}',
   related_listing_id=listing_id,
  )

 @dp.message(F.text.in_({'بازار بازیکنان', 'بازیکنان برای فروش', 'Players for Sale'}))
 @dp.message(Command('market'))
 async def marketplace(m: Message):
  await show_marketplace(m)

 @dp.callback_query(F.data.startswith('market:page:'))
 async def market_page(c: CallbackQuery):
  if not allowed(c.from_user.id):
   return await c.answer('⛔️ دسترسی شما ثبت نشده است.', show_alert=True)
  try: offset = parse_bounded_int(c.data.rsplit(':',1)[1], minimum=0, maximum=10**9)
  except ValueError: return await c.answer('شماره صفحه نامعتبر است.', show_alert=True)
  await show_marketplace(c.message, offset=offset, edit=True)
  await c.answer()

 @dp.message(Command('id'))
 async def getid(m: Message):
  if owner(m.from_user.id): await m.answer(f'👑 آیدی عددی مالک: <code>{m.from_user.id}</code>')
  else: await safe_answer(m, pe('این دستور مخصوص مالک ربات است.'))

 @dp.callback_query(F.data=='adm:addteam')
 async def adm_addteam(c: CallbackQuery, state: FSMContext):
  s=state
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  await s.clear()
  await s.set_state(S.bulkteams)
  await safe_answer(c.message, pe('🏟️ لطفاً هر تیم را در یک خط وارد کنید:\nنام تیم: آیدی عددی مدیر\nیا نام تیم: @username\n\nنمونه:\nرئال مادرید: 123456789\nبارسلونا: @ExampleUser\n\nاگر یوزرنیم وارد کنید، مدیر باید یک‌بار ربات را /start کند تا شناسه عددی او ثبت شود. آیدی عددی مستقیماً ثبت می‌شود.'))
  await c.answer()

 @dp.message(F.text.in_({'قرارداد جدید', '📝 قرارداد جدید'}))
 @dp.message(Command('newcontract'))
 async def new(m: Message, state: FSMContext):
  s=state
  await s.clear()
  t=team(m.from_user.id)
  if t:
   old_id=t['id']
  elif owner(m.from_user.id):
   teams=q('SELECT id,name FROM teams WHERE active=1 ORDER BY name')
   if not teams:
    return await safe_answer(m, pe('⚠️ هنوز تیم فعالی ثبت نشده است. ابتدا از پنل مدیریت، تیم‌ها را ثبت کنید.'),reply_markup=admin_kb())
   await s.set_state(S.source)
   return await safe_answer(m, pe('👑 برای ثبت قرارداد توسط مالک، ابتدا تیم مبدأ را انتخاب کنید:'),reply_markup=team_keyboard_markup(teams))
  else:
   return await safe_answer(m, pe('⛔️ برای ثبت قرارداد، حساب شما باید به‌عنوان مدیر یک تیم فعال ثبت شده باشد.'))
  destinations=q('SELECT id FROM teams WHERE active=1 AND id<>?',(old_id,))
  if not destinations:return await safe_answer(m, pe('⚠️ برای ثبت قرارداد، دست‌کم یک تیم مقصد فعال باید در سامانه وجود داشته باشد.'))
  await s.update_data(old=old_id); await s.set_state(S.player); await safe_answer(m, pe('🗣️ لطفاً نام بازیکن را وارد کنید.'))

 @dp.message(S.source)
 async def choose_source(m: Message, state: FSMContext):
  s=state
  name=clean_input(m.text or '')
  selected=find_active_team_by_display(name)
  if not selected:
   return await safe_answer(m, pe('⚠️ لطفاً تیم مبدأ را از فهرست نمایش‌داده‌شده انتخاب کنید.'))
  destinations=q('SELECT id FROM teams WHERE active=1 AND id<>?',(selected['id'],))
  if not destinations:
   await s.clear()
   return await safe_answer(m, pe('⚠️ تیم مقصد فعالی وجود ندارد؛ ابتدا تیم دیگری ثبت کنید.'),reply_markup=admin_kb())
  await s.update_data(old=selected['id']); await s.set_state(S.player)
  await safe_answer(m, pe('🗣️ لطفاً نام بازیکن را وارد کنید.'),reply_markup=admin_kb())

 @dp.message(F.text.in_({'افزودن تیم', '➕ افزودن تیم'}))
 @dp.message(Command('addteam'))
 async def admin_addteam_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این عملیات صرفاً برای مالکین ربات امکان‌پذیر است.'))
  await s.clear()
  await s.set_state(S.bulkteams)
  await safe_answer(m, pe('🏟️ لطفاً هر تیم را در یک خط وارد کنید:\nنام تیم: آیدی عددی مدیر\nیا نام تیم: @username\n\nنمونه:\nرئال مادرید: 123456789\nبارسلونا: @ExampleUser\n\nبرای ثبت با یوزرنیم، مدیر باید یک‌بار /start را بزند.'))

 @dp.message(F.text.in_({'افزودن مالک', '👑 افزودن مالک'}))
 @dp.message(Command('addowner'))
 async def admin_addowner_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این عملیات صرفاً برای مالکین ربات امکان‌پذیر است.'))
  await s.clear()
  await s.set_state(S.ownerid)
  await safe_answer(m, pe('👑 لطفاً آیدی عددی مالک جدید را ارسال فرمایید:'))

 @dp.message(F.text.in_({'منوی اصلی', '🔙 منوی اصلی'}))
 async def admin_back_button(m: Message, state: FSMContext):
  s=state
  await s.clear()
  if not allowed(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽ به منوی اصلی بازگشتید.'), reply_markup=main_kb(owner(m.from_user.id)))

 @dp.message(F.text.in_({'تیم‌ها', '📋 تیم‌ها'}))
 async def admin_teams_button(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM teams WHERE active=1')
  await safe_answer(m, pe('🏟️ تیم‌های ثبت‌شده\n'+('\n'.join(f"{team_display(x['name'])} — <code>{', '.join(map(str, manager_ids(x['id'])))}</code>" for x in rows) or '📋 هیچ تیم فعالی ثبت نشده است.')))

 @dp.message(F.text.in_({'قراردادها', '📑 قراردادها'}))
 async def admin_deals_button(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM deals ORDER BY id DESC LIMIT 20')
  await safe_answer(m, pe('📑 قراردادهای اخیر\n'+('\n'.join(f"#{x['id']} {html_escape(str(x['player'] or ''))} — {html_escape(str(x['status'] or ''))}" for x in rows) or '📑 قراردادی ثبت نشده است.')))

 @dp.message(F.text.in_({'حذف تیم', '🗑️ حذف تیم'}))
 async def admin_remove_team_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM teams WHERE active=1')
  if not rows:
   return await safe_answer(m, pe('📋 هیچ تیم فعالی برای حذف وجود ندارد.'))
  await s.clear()
  await s.set_state(S.remteamid)
  await safe_answer(m, pe('🗑️ لطفاً آیدی عددی مدیر تیمی را که می‌خواهید غیرفعال شود ارسال کنید:'))

 @dp.message(F.text.in_({'حذف مالک', '➖ حذف مالک'}))
 async def admin_remove_owner_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT tg FROM owners WHERE tg<>?',(OWNER,))
  if not rows:
   return await safe_answer(m, pe('📋 مالک دیگری برای حذف ثبت نشده است.'))
  await s.clear()
  await s.set_state(S.ownerremove)
  await safe_answer(m, pe('👑 آیدی عددی مالک موردنظر برای حذف را ارسال کنید:\n'+'\n'.join(str(r['tg']) for r in rows)))

 @dp.message(S.bulkteams)
 async def bulkteams(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ دسترسی این عملیات فقط برای مالک ربات است.'))
  lines=(m.text or '').splitlines(); added=[]; pending=[]; rejected=[]; bad=[]
  for line in lines:
   line=line.strip()
   if not line: continue
   if ':' not in line:
    bad.append(line); continue
   name, external_id=line.split(':',1)
   name=name.strip(); external_id=external_id.strip()
   if not name or len(name)>80 or not external_id:
    bad.append(line); continue
   try:
    numeric = ascii_digits(external_id)
    if numeric.isdigit():
     manager_id = parse_bounded_int(numeric, minimum=1, maximum=9_999_999_999_999_999)
     store.add_team_with_manager(name, manager_id)
     added.append(f'{html_escape(name)} — آیدی {manager_id}')
    else:
     username=norm_username(external_id)
     if not valid_username(username):
      bad.append(line); continue
     q('INSERT INTO pending_teams(name,username) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET username=excluded.username',(name,username))
     pending.append(f'{html_escape(name)} — @{html_escape(username)}')
   except (sqlite3.IntegrityError, ValueError) as exc:
    logging.warning('Bulk team row rejected: %s (%s)', name, exc)
    rejected.append(f'{html_escape(name)} — {html_escape(external_id)}')
  await s.clear()
  parts=[]
  if added: parts.append('✅ تیم‌های ثبت‌شده/فعال‌شده با مدیر:\n'+'\n'.join(added))
  if pending: parts.append('⏳ تیم‌های در انتظار شروع مدیر:\n'+'\n'.join(pending)+'\nمدیر باید با همان حساب کاربری یک‌بار /start را بزند.')
  if rejected: parts.append('⚠️ موارد تکراری یا دارای مدیر متعارض:\n'+'\n'.join(rejected))
  if bad: parts.append('❗ خطوط نامعتبر:\n'+'\n'.join(html_escape(x) for x in bad))
  if not parts: parts=['⚠️ هیچ تیمی ثبت نشد. قالب را به‌شکل «نام تیم: آیدی عددی یا @username» ارسال کنید.']
  await safe_answer(m, '\n\n'.join(parts))

 @dp.message(S.remteamid)
 async def remove_team_by_id(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  try: manager_id=parse_bounded_int(m.text, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ لطفاً آیدی عددی معتبر ارسال کنید.'))
  linked=q('SELECT team_id FROM team_managers WHERE tg=?',(manager_id,),True)
  if not linked:
   await s.clear()
   return await safe_answer(m, pe('⚠️ مدیری با این آیدی پیدا نشد.'), reply_markup=admin_kb())
  team_id=linked['team_id']
  last_manager=q('SELECT COUNT(*) n FROM team_managers WHERE team_id=?',(team_id,),True)['n']==1
  affected_listings=q("SELECT * FROM player_listings WHERE seller_team=? AND status IN ('active','pending')", (team_id,)) if last_manager else []
  pending_buys=q("SELECT seller_team,player FROM player_listings WHERE buyer_team=? AND status='pending'", (team_id,)) if last_manager else []
  manager_buys=q("SELECT seller_team,player FROM player_listings WHERE buyer_tg=? AND status='pending'", (manager_id,))
  try: store.remove_manager(manager_id)
  except Exception:
   logging.exception('Failed to remove team manager %s', manager_id)
   return await safe_answer(m, pe('⚠️ حذف مدیر انجام نشد؛ دوباره تلاش کنید.'), reply_markup=admin_kb())
  if last_manager:
   for listing in affected_listings: await edit_listing_channel(listing, 'تیم فروشنده غیرفعال شد؛ آگهی لغو شد')
   for listing in affected_listings:
    if listing['buyer_team']:
     await send_team(listing['buyer_team'], f'ℹ️ درخواست خرید بازیکن «{html_escape(listing["player"])}» به دلیل غیرفعال شدن تیم فروشنده لغو شد.')
   for pending_buy in pending_buys:
    await send_team(pending_buy['seller_team'], f'ℹ️ درخواست خرید «{html_escape(pending_buy["player"])}» به دلیل غیرفعال شدن تیم خریدار لغو شد.')
  else:
   for pending_buy in manager_buys:
    await send_team(pending_buy['seller_team'], f'ℹ️ درخواست خرید «{html_escape(pending_buy["player"])}» به دلیل حذف مدیر ثبت‌کننده لغو شد؛ آگهی دوباره فعال است.')
  await s.clear()
  await safe_answer(m, pe('✅ دسترسی مدیر حذف شد. اگر مدیر دیگری باقی نمانده باشد، تیم و درخواست‌های مرتبط نیز غیرفعال/تعیین تکلیف شدند.'), reply_markup=admin_kb())

 @dp.message(S.ownerremove)
 async def remove_owner_by_id(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالکین ربات مجاز است.'))
  try: target=parse_bounded_int(m.text, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ لطفاً آیدی عددی معتبر ارسال کنید.'))
  if target==OWNER:
   return await safe_answer(m, pe('🔒 امکان حذف مالک اصلی ربات وجود ندارد.'))
  changed=q('DELETE FROM owners WHERE tg=?',(target,))
  await s.clear()
  await safe_answer(m, pe('✅ دسترسی مالک با موفقیت لغو شد.' if changed else '⚠️ این آیدی در فهرست مالکان وجود ندارد.'),reply_markup=admin_kb())

 @dp.callback_query(F.data=='adm:addowner')
 async def adm_addowner(c: CallbackQuery, state: FSMContext):
  s=state
  if not owner(c.from_user.id): return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  await s.clear()
  await s.set_state(S.ownerid); await safe_answer(c.message, pe('👑 لطفاً شناسهٔ عددی مالک جدید را ارسال فرمایید:')); await c.answer()

 @dp.message(S.ownerid)
 async def ownerid(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id): return
  v=(m.text or '').strip()
  try: target=parse_bounded_int(v, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ شناسهٔ واردشده معتبر نیست؛ لطفاً یک عدد مثبت ارسال فرمایید.'))
  if owner(target):
   await s.clear()
   return await safe_answer(m, pe('ℹ️ این حساب از قبل مالک ربات است.'))
  q('INSERT INTO owners(tg) VALUES(?)',(target,)); await s.clear(); await safe_answer(m, pe('✅ مالک جدید با موفقیت ثبت شد.'))
  await send_queued(target, pe('👑 دسترسی مالکیت ربات برای شما فعال شد.'))

 @dp.callback_query(F.data=='adm:removeowner')
 async def adm_removeowner(c: CallbackQuery):
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  rows=q('SELECT tg FROM owners WHERE tg<>?',(OWNER,))
  if not rows: return await c.answer('📋 مالک دیگری برای حذف در سامانه ثبت نشده است.',show_alert=True)
  await safe_answer(c.message, pe('👑 مالک موردنظر را برای حذف انتخاب فرمایید:'),reply_markup=kb([[(str(r['tg']),'adm:owner-del:'+str(r['tg']))] for r in rows]))
  await c.answer()

 @dp.callback_query(F.data.startswith('adm:owner-del:'))
 async def adm_owner_del(c: CallbackQuery):
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  try: target=parse_bounded_int(c.data.rsplit(':',1)[1], minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await c.answer('شناسه مالک نامعتبر است.', show_alert=True)
  if target==OWNER: return await c.answer('🔒 امکان حذف مالک اصلی ربات وجود ندارد.',show_alert=True)
  q('DELETE FROM owners WHERE tg=?',(target,))
  await safe_answer(c.message, pe('✅ دسترسی مالک انتخاب‌شده با موفقیت لغو شد.'))
  await c.answer()

 @dp.callback_query(F.data=='adm:teams')
 async def adm_teams(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM teams WHERE active=1')
  await safe_answer(c.message, pe('🏟️ تیم‌های ثبت‌شده\n'+('\n'.join(f"{team_display(x['name'])} — <code>{', '.join(map(str, manager_ids(x['id'])))}</code>" for x in rows) or '📋 در حال حاضر هیچ تیمی در سامانه ثبت نشده است.')))
  await c.answer()

 @dp.callback_query(F.data=='adm:remteam')
 async def adm_remteam(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM teams WHERE active=1')
  if not rows:return await c.answer('📋 در حال حاضر هیچ تیمی در سامانه ثبت نشده است.',show_alert=True)
  await safe_answer(c.message, pe('🗑️ لطفاً تیم موردنظر برای غیرفعال‌سازی را انتخاب فرمایید:'),reply_markup=kb([[(team_display(x['name']),'adm:delteam:'+str(x['id']))] for x in rows])); await c.answer()

 @dp.callback_query(F.data.startswith('adm:delteam:'))
 async def adm_delteam(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.', show_alert=True)
  try: team_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه تیم نامعتبر است.', show_alert=True)
  affected_listings = q("SELECT * FROM player_listings WHERE seller_team=? AND status IN ('active','pending')", (team_id,))
  pending_buys = q("SELECT seller_team,player FROM player_listings WHERE buyer_team=? AND status='pending'", (team_id,))
  try:
   store.deactivate_team(team_id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Could not deactivate team %s', team_id)
   return await c.answer('غیرفعال‌سازی تیم انجام نشد.', show_alert=True)
  for listing in affected_listings:
   await edit_listing_channel(listing, 'تیم فروشنده غیرفعال شد؛ آگهی لغو شد')
   if listing['buyer_team']:
    await send_team(listing['buyer_team'], f'ℹ️ درخواست خرید بازیکن «{html_escape(listing["player"])}» به دلیل غیرفعال شدن تیم فروشنده لغو شد.')
  for pending_buy in pending_buys:
   await send_team(pending_buy['seller_team'], f'ℹ️ درخواست خرید «{html_escape(pending_buy["player"])}» به دلیل غیرفعال شدن تیم خریدار لغو شد.')
  await safe_answer(c.message, pe('🗑️ تیم و دسترسی مدیران آن غیرفعال شد؛ آگهی‌ها و قراردادهای باز نیز تعیین تکلیف شدند.'))
  await c.answer()

 @dp.callback_query(F.data=='adm:deals')
 async def adm_deals(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM deals ORDER BY id DESC LIMIT 20')
  await safe_answer(c.message, pe('📑 قراردادهای اخیر\n'+('\n'.join(f"#{x['id']} {html_escape(str(x['player'] or ''))} — {html_escape(str(x['status'] or ''))}" for x in rows) or '📑 در حال حاضر قراردادی ثبت نشده است.'))); await c.answer()

 @dp.message(S.player)
 async def player(m: Message, state: FSMContext):
  s=state
  value=(m.text or '').strip()
  if not value or len(value)>100:return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه باشد.'))
  await s.update_data(player=value); await s.set_state(S.pos)
  
  positions = ['گلر', 'دفاع راست', 'دفاع چپ', 'دفاع وسط', 'هافبک دفاعی', 'هافبک هجومی', 'هافبک راست', 'هافبک چپ', 'وینگر راست', 'وینگر چپ', 'مهاجم نوک', 'چندپسته']
  kb_rows = []
  for i in range(0, len(positions), 2):
      kb_rows.append([KeyboardButton(text=p) for p in positions[i:i+2]])
  markup = ReplyKeyboardMarkup(keyboard=kb_rows, resize_keyboard=True)
  await safe_answer(m, pe('⚽️ لطفاً پست تخصصی بازیکن را انتخاب فرمایید:'), reply_markup=markup)

 @dp.message(S.pos)
 async def pos(m: Message, state: FSMContext):
  s=state
  pos=(m.text or '').strip()
  valid_positions = ['گلر', 'دفاع راست', 'دفاع چپ', 'دفاع وسط', 'هافبک دفاعی', 'هافبک هجومی', 'هافبک راست', 'هافبک چپ', 'وینگر راست', 'وینگر چپ', 'مهاجم نوک', 'چندپسته']
  if pos not in valid_positions:
      return await safe_answer(m, pe('⚠️ لطفاً یکی از پست‌های نمایش‌داده‌شده در کیبورد را انتخاب فرمایید.'))
  await s.update_data(pos=pos); z=await s.get_data(); ts=q('SELECT * FROM teams WHERE active=1 AND id<>?',(z['old'],))
  if not ts:
   await s.clear(); return await safe_answer(m, pe('⚠️ تیم مقصد فعالی وجود ندارد؛ عملیات لغو شد.'),reply_markup=main_kb())
  await s.set_state(S.dest); await safe_answer(m, pe('🏟️ لطفاً تیم مقصد را از کیبورد انتخاب فرمایید:'),reply_markup=team_keyboard_markup(ts))

 @dp.message(S.dest)
 async def dest(m: Message, state: FSMContext):
  s = state
  data = await s.get_data()
  old_id = data.get('old')
  current_team = team(m.from_user.id)
  if not owner(m.from_user.id) and (not current_team or current_team['id'] != old_id):
   return await safe_answer(m, pe('⛔️ دسترسی مجاز نیست یا تیم مبدأ با تیم شما تطابق ندارد.'))
  destination = find_active_team_by_display(m.text or '')
  if not destination:
   return await safe_answer(m, pe('⚠️ لطفاً یکی از تیم‌های نمایش‌داده‌شده در صفحه‌کلید را دقیقاً انتخاب فرمایید.'))
  if destination['id'] == old_id:
   return await safe_answer(m, pe('⚠️ تیم مقصد نمی‌تواند همان تیم مبدأ باشد.'))
  await s.update_data(new=int(destination['id']))
  await s.set_state(S.amount)
  await safe_answer(m, pe('💵 لطفاً مبلغ قرارداد را به عدد وارد فرمایید.\n\nبرای مثال: 10000'))

 @dp.message(S.amount)
 async def amount(m: Message, state: FSMContext):
  s=state
  try: amount_value=parse_bounded_int(m.text, minimum=0, maximum=999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ لطفاً مبلغ قرارداد را به‌صورت عددی غیرمنفی و حداکثر ۱۲ رقمی وارد فرمایید.\n\nبرای مثال: 10000'))
  await s.update_data(amount=amount_value); await s.set_state(S.duration); await safe_answer(m, pe('🗓️ لطفاً مدت‌زمان قرارداد را وارد فرمایید:'))

 @dp.message(S.duration)
 async def duration(m: Message, state: FSMContext):
  s=state
  z=await s.get_data()
  old=q('SELECT * FROM teams WHERE id=? AND active=1',(z.get('old'),),True)
  new=q('SELECT * FROM teams WHERE id=? AND active=1',(z.get('new'),),True)
  duration_value=(m.text or '').strip()
  still_authorized = owner(m.from_user.id) or bool(q('SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1', (z.get('old'), m.from_user.id), True))
  if not still_authorized:
   await s.clear()
   return await safe_answer(m, pe('⛔️ دسترسی شما هنگام ثبت قرارداد تغییر کرده است؛ عملیات لغو شد.'), reply_markup=main_kb())
  if not old or not new or old['id'] == new['id'] or not duration_value or len(duration_value)>80:
   await s.clear(); return await safe_answer(m, pe('⚠️ اطلاعات تیم یا مدت قرارداد معتبر نیست؛ لطفاً فرایند ثبت قرارداد را دوباره آغاز کنید.'),reply_markup=main_kb())
  if 'فصل' not in duration_value:
   duration_value += ' فصل'
  player_name = str(z.get('player') or '').strip()
  try:
   i = store.create_deal(
    player=player_name,
    position=z.get('pos'),
    old_team=int(z['old']),
    new_team=int(z['new']),
    amount=int(z['amount']),
    duration=duration_value,
    proposer_id=m.from_user.id,
   )
  except ValueError as exc:
   await s.clear()
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'), reply_markup=main_kb(owner(m.from_user.id)))
  except Exception:
   logging.exception('Could not create transfer deal')
   await s.clear()
   return await safe_answer(m, pe('⚠️ ثبت قرارداد انجام نشد؛ لطفاً دوباره تلاش کنید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await s.clear()
  await safe_answer(m, pe('✅ پیشنهاد قرارداد ثبت شد و برای تیم مقصد ارسال می‌شود.'),reply_markup=main_kb(owner(m.from_user.id)))
  await toturn(i)
  x = deal(i)
  if x:
   await channel(f'📨 <b>پیشنهاد قرارداد جدید</b>\n\n{form(x, is_channel=True)}\n\n⏳ وضعیت: در انتظار بررسی تیم مقصد')

 @dp.callback_query(F.data.startswith('deal:accept:'))
 async def deal_accept(c: CallbackQuery):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or not is_turn(c.from_user.id, x):
   return await c.answer('این قرارداد برای بررسی به حساب شما ارجاع نشده است.', show_alert=True)
  if x['status'] not in ('pending', 'counter'):
   return await c.answer('وضعیت این قرارداد امکان تأیید ندارد.', show_alert=True)
  cur = q("UPDATE deals SET status='confirming',turn=?,turn_team=? WHERE id=? AND status IN ('pending','counter')", (x['proposer'], x['old'], i))
  if cur != 1:
   return await c.answer('این قرارداد هم‌زمان تغییر کرده است؛ صفحه را دوباره بررسی کنید.', show_alert=True)
  current = deal(i)
  keyboard = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('✅ نهایی‌سازی قرارداد', callback_data=f'deal:final:{i}', style='success'),
   inline_button('❌ لغو قرارداد', callback_data=f'deal:cancel:{i}', style='danger')
  ]])
  text = '🤝 طرف مقابل پیشنهاد را پذیرفت؛ لطفاً تأیید نهایی فرمایید:\n\n' + form(current)
  notified = set(manager_ids(x['old']))
  if x['proposer']:
   notified.add(x['proposer'])
  for target in notified:
   target_team = x['old'] if q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (x['old'], target), True) else None
   await send_queued(target, text, keyboard, related_team_id=target_team)
  await c.message.edit_reply_markup(reply_markup=None)
  await c.answer('تأیید اولیه ثبت شد؛ برای طرف مقابل ارسال شد.')

 @dp.callback_query(F.data.startswith('deal:final:'))
 async def deal_final(c: CallbackQuery):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] != 'confirming' or not is_turn(c.from_user.id, x):
   return await c.answer('این قرارداد در انتظار تأیید نهایی شما نیست.', show_alert=True)
  try:
   store.finalize_deal(i, x['turn_team'], c.from_user.id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to finalize contract %s', i)
   return await c.answer('نهایی‌سازی قرارداد انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  final_x = deal(i)
  await channel('🎉 <b>قرارداد نهایی شد!</b>\n\n' + form(final_x, is_channel=True))
  await send_team(x['old'], '🎉 قرارداد نهایی شد!\n' + form(final_x))
  await send_team(x['new'], '🎉 قرارداد نهایی شد!\n' + form(final_x))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear finalized deal keyboard', exc_info=True)
  await c.answer('✅ قرارداد نهایی و مالکیت بازیکنان اصلی و طاق به‌روزرسانی شد.')

 @dp.callback_query(F.data.startswith('deal:cancel:'))
 async def deal_cancel(c: CallbackQuery):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] in ('completed', 'cancelled'):
   return await c.answer('این قرارداد دیگر فعال نیست.', show_alert=True)
  is_party = bool(q('SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=? AND tm.team_id IN (?,?) AND t.active=1', (c.from_user.id, x['old'], x['new']), True))
  if not is_party and not owner(c.from_user.id):
   return await c.answer('فقط مدیران دو تیم یا مالک ربات می‌توانند قرارداد را لغو کنند.', show_alert=True)
  changed = q("UPDATE deals SET status='cancelled' WHERE id=? AND status NOT IN ('completed','cancelled')", (i,))
  if changed != 1:
   return await c.answer('قرارداد هم‌زمان تغییر کرده است.', show_alert=True)
  await channel(f'❌ <b>قرارداد شماره {i} لغو شد</b>\n🗣️ بازیکن: {html_escape(str(x["player"]))}\n✍️ تیم قبلی: {team_display(x["oldname"])}\n🤝 تیم جدید: {team_display(x["newname"])}\n💵 مبلغ: {int(x["amount"] or 0):,} کا')
  await send_team(x['old'], f'❌ قرارداد #{i} لغو شد')
  await send_team(x['new'], f'❌ قرارداد #{i} لغو شد')
  await c.message.edit_reply_markup(reply_markup=None)
  await c.answer('قرارداد لغو شد.')

 @dp.callback_query(F.data.startswith('deal:edit:'))
 async def deal_edit_start(c: CallbackQuery, state: FSMContext):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] not in ('pending', 'counter') or not is_turn(c.from_user.id, x):
   return await c.answer('شما اجازه ویرایش این قرارداد را ندارید.', show_alert=True)
  await state.clear()
  await state.update_data(i=i)
  await state.set_state(S.edit)
  await c.message.answer('✏️ لطفاً مبلغ جدید را به عدد وارد کنید. برای لغو /cancel را بفرستید.')
  await c.answer()

 @dp.message(S.edit)
 async def editval(m: Message, state: FSMContext):
  data = await state.get_data()
  i = data.get('i')
  try: value_num=parse_bounded_int(m.text, minimum=0, maximum=10**12)
  except ValueError: value_num=None
  x = deal(i) if i else None
  if value_num is None or not x or x['status'] not in ('pending', 'counter') or not is_turn(m.from_user.id, x):
   return await safe_answer(m, pe('⚠️ مبلغ نامعتبر است یا دسترسی لازم را ندارید.'))
  other_team = x['old'] if x['turn_team'] == x['new'] else x['new']
  other = q('SELECT tg FROM teams WHERE id=? AND active=1', (other_team,), True)
  if not other:
   return await safe_answer(m, pe('⚠️ تیم مقابل فعال نیست؛ عملیات انجام نشد.'))
  changed = q("UPDATE deals SET amount=?,status='counter',turn=?,turn_team=? WHERE id=? AND status IN ('pending','counter')", (value_num, other['tg'], other_team, i))
  if changed != 1:
   return await safe_answer(m, pe('⚠️ قرارداد هم‌زمان تغییر کرده است؛ دوباره بررسی کنید.'))
  await state.clear()
  await safe_answer(m, pe('✏️ مبلغ اصلاح شد و برای طرف مقابل ارسال گردید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await toturn(i)

 @dp.callback_query(F.data.startswith('deal:swap:'))
 async def deal_swap_start(c: CallbackQuery, state: FSMContext):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] not in ('pending', 'counter') or not is_turn(c.from_user.id, x):
   return await c.answer('شما اجازه پیشنهاد طاق در این قرارداد را ندارید.', show_alert=True)
  await state.clear()
  await state.update_data(i=i)
  await state.set_state(S.swapname)
  await c.message.answer('🔄 نام بازیکن طاق را وارد کنید؛ فقط همین نام لازم است، نه فهرست بازیکنان تیم. برای لغو /cancel را بفرستید.')
  await c.answer()

 @dp.message(S.swapname)
 async def swapname(m: Message, state: FSMContext):
  offered = (m.text or '').strip()
  if not offered or len(offered) > 100 or '\n' in offered:
   return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه و در یک خط باشد.'))
  await state.update_data(swap=offered)
  await state.set_state(S.swapcash)
  await safe_answer(m, pe('💵 مبلغ اضافه را به عدد وارد کنید؛ بدون مبلغ، عدد ۰ را ارسال کنید:'))

 @dp.message(S.swapcash)
 async def swapcash(m: Message, state: FSMContext):
  data = await state.get_data()
  i = data.get('i')
  try: value_num=parse_bounded_int(m.text, minimum=0, maximum=10**12)
  except ValueError: value_num=None
  x = deal(i) if i else None
  if value_num is None or not x or x['status'] not in ('pending', 'counter') or not is_turn(m.from_user.id, x):
   return await safe_answer(m, pe('⚠️ مبلغ اضافه نامعتبر است یا دسترسی لازم را ندارید.'))
  offered = (data.get('swap') or '').strip()
  if not offered or len(offered) > 100:
   await state.clear()
   return await safe_answer(m, pe('⚠️ نام بازیکن پیشنهادی معتبر نیست؛ لطفاً پیشنهاد طاق را دوباره ثبت کنید.'))
  try:
   store.set_swap_offer(i, m.from_user.id, offered, value_num)
  except ValueError as exc:
   return await safe_answer(m, pe(f'⛔️ {html_escape(str(exc))}'))
  except Exception:
   logging.exception('Could not atomically reserve proposed swap player for deal %s', i)
   await state.clear()
   return await safe_answer(m, pe('⚠️ ثبت پیشنهاد طاق انجام نشد؛ لطفاً دوباره تلاش کنید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await state.clear()
  await safe_answer(m, pe('🤝 پیشنهاد بازیکن طاق ثبت شد و برای طرف مقابل ارسال گردید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await toturn(i)

 @dp.callback_query(F.data.startswith('market:buy:'))
 async def market_buy(c: CallbackQuery):
  buyer = team(c.from_user.id)
  if not buyer:
   return await c.answer('فقط مدیران تیم‌های ثبت‌شده می‌توانند درخواست خرید ارسال کنند.', show_alert=True)
  try: listing_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  listing = q("SELECT l.*, t.name seller_name FROM player_listings l JOIN teams t ON t.id=l.seller_team WHERE l.id=? AND t.active=1", (listing_id,), True)
  if not listing or listing['status'] != 'active':
   return await c.answer('این آگهی دیگر برای خرید در دسترس نیست.', show_alert=True)
  try:
   token = store.create_purchase_request(listing_id, buyer['id'], c.from_user.id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to register player purchase request')
   return await c.answer('ثبت درخواست خرید انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  seller_team_name = html_escape(listing['seller_name'])
  buyer_team_name = html_escape(buyer['name'])
  keyboard = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('✅ تأیید خرید', callback_data=f'market:approve:{listing_id}:{token}', style='success'),
   inline_button('❌ رد خرید', callback_data=f'market:reject:{listing_id}:{token}', style='danger'),
  ]])
  queued = await send_team(
   listing['seller_team'],
   f'🛒 <b>درخواست خرید بازیکن</b>\n\n⚽ بازیکن: {html_escape(listing["player"])}\n'
   f'🏟️ تیم خریدار: {buyer_team_name}\n💵 قیمت آگهی: {listing["price"]:,} کا\n'
   f'برای نهایی‌شدن انتقال، درخواست را تأیید یا رد کنید.',
   keyboard,
  )
  if queued == 0:
   try: store.reject_or_withdraw(listing_id, token, buyer_tg=c.from_user.id)
   except Exception: logging.exception('Could not roll back orphaned purchase request')
   return await c.answer('برای تیم فروشنده هیچ مدیر فعالی ثبت نشده است؛ درخواست ثبت نشد.', show_alert=True)
  withdraw = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('لغو درخواست خرید', callback_data=f'market:withdraw:{listing_id}:{token}', style='danger')
  ]])
  await safe_answer(c.message, pe(f'✅ درخواست خرید بازیکن «{html_escape(listing["player"])}» از تیم {seller_team_name} ثبت شد و اعلان آن در صف ارسال به فروشنده قرار گرفت.\nپس از تأیید تیم فروشنده، انتقال نهایی می‌شود.\n⚠️ پرداخت واقعی از طریق ربات انجام نمی‌شود و باید جداگانه هماهنگ شود.'), reply_markup=withdraw)
  await c.answer('درخواست خرید برای تیم فروشنده ثبت شد.')

 @dp.callback_query(F.data.startswith('market:approve:'))
 async def market_approve(c: CallbackQuery):
  seller = team(c.from_user.id)
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  if not seller:
   return await c.answer('فقط مدیر تیم فروشنده می‌تواند درخواست را تأیید کند.', show_alert=True)
  listing = q('SELECT * FROM player_listings WHERE id=?', (listing_id,), True)
  if not listing or listing['seller_team'] != seller['id']:
   return await c.answer('این درخواست متعلق به تیم شما نیست.', show_alert=True)
  try:
   completed = store.approve_purchase(listing_id, token, seller['id'], c.from_user.id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to approve player purchase')
   return await c.answer('نهایی‌سازی انتقال انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  buyer_team_id = completed['buyer_team']
  buyer_row = q('SELECT id,name FROM teams WHERE id=?', (buyer_team_id,), True)
  buyer_name = html_escape(buyer_row['name']) if buyer_row else 'تیم خریدار'
  await send_team(seller['id'], f'✅ انتقال بازیکن «{html_escape(completed["player"])}» تأیید شد.\n🏟️ تیم خریدار: {buyer_name}\n💵 مبلغ ثبت‌شده: {completed["price"]:,} کا')
  if buyer_row:
   await send_team(buyer_team_id, f'🎉 خرید بازیکن «{html_escape(completed["player"])}» توسط تیم شما تأیید شد.\n🏟️ تیم فروشنده: {html_escape(seller["name"])}\n💵 مبلغ ثبت‌شده: {completed["price"]:,} کا')
  await edit_listing_channel(listing, 'فروخته شد')
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear purchase keyboard', exc_info=True)
  await c.answer('✅ انتقال بازیکن نهایی شد.')

 @dp.callback_query(F.data.startswith('market:reject:'))
 async def market_reject(c: CallbackQuery):
  seller = team(c.from_user.id)
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  if not seller:
   return await c.answer('فقط مدیر تیم فروشنده می‌تواند درخواست را رد کند.', show_alert=True)
  try:
   rejected = store.reject_or_withdraw(listing_id, token, seller_team=seller['id'], seller_tg=c.from_user.id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  buyer_team_id = rejected.get('buyer_team')
  if buyer_team_id:
   await send_team(buyer_team_id, f'❌ درخواست خرید بازیکن «{html_escape(rejected["player"])}» توسط تیم فروشنده رد شد. آگهی دوباره در بازار فعال است.')
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear rejected purchase keyboard', exc_info=True)
  await c.answer('درخواست خرید رد شد و آگهی دوباره فعال شد.')

 @dp.callback_query(F.data.startswith('market:withdraw:'))
 async def market_withdraw(c: CallbackQuery):
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  try:
   withdrawn = store.reject_or_withdraw(listing_id, token, buyer_tg=c.from_user.id)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  await send_team(withdrawn['seller_team'], f'ℹ️ درخواست خرید بازیکن «{html_escape(withdrawn["player"])}» توسط خریدار پس گرفته شد؛ آگهی همچنان فعال است.')
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear withdrawn purchase keyboard', exc_info=True)
  await c.answer('درخواست خرید لغو شد.')

 @dp.callback_query(F.data.startswith('market:remove:'))
 async def market_remove(c: CallbackQuery):
  seller = team(c.from_user.id)
  try: listing_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=10**12)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  listing = q('SELECT * FROM player_listings WHERE id=?', (listing_id,), True)
  if not listing or not seller or seller['id'] != listing['seller_team']:
   return await c.answer('فقط تیم ثبت‌کننده می‌تواند آگهی را حذف کند.', show_alert=True)
  cur = q("UPDATE player_listings SET status='cancelled',request_token=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='active'", (listing_id,))
  if cur != 1:
   return await c.answer('این آگهی دیگر فعال نیست.', show_alert=True)
  await edit_listing_channel(listing, 'لغو شد')
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear removed listing keyboard', exc_info=True)
  await c.answer('آگهی از بازار حذف شد و وضعیت آن در کانال اصلاح شد.')
 @dp.callback_query(F.data=='stats')
 async def stats(c: CallbackQuery):
  if not allowed(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  await safe_answer(c.message, pe(f"📊 تیم‌ها: {q('SELECT COUNT(*) n FROM teams WHERE active=1',one=True)['n']}\n🤝 قراردادهای نهایی: {q('SELECT COUNT(*) n FROM deals WHERE status=\"completed\"',one=True)['n']}")); await c.answer()

 @dp.callback_query()
 async def callback_fallback(c: CallbackQuery):
  await c.answer('این دکمه دیگر معتبر نیست؛ لطفاً منو را دوباره باز کنید.', show_alert=False)

 @dp.message()
 async def fallback(m: Message):
  if not allowed(m.from_user.id):return await safe_answer(m, pe('⛔ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽️ لطفاً از منوی ربات استفاده فرمایید.'))

 async def health_handler(request):
  try:
   d.execute('SELECT 1').fetchone()
   return web.json_response({'status': 'ok', 'database': 'ok'})
  except Exception:
   logging.exception('Health check database query failed')
   return web.json_response({'status': 'error', 'database': 'unavailable'}, status=503)

 app=web.Application()
 app.router.add_get('/',lambda r:web.Response(text='OK'))
 app.router.add_get('/health',health_handler)
 runner=web.AppRunner(app)
 await runner.setup()
 await web.TCPSite(runner,'0.0.0.0',int(os.getenv('PORT','10000'))).start()
 await bot.delete_webhook(drop_pending_updates=False)
 await verify_channel_access()
 q("UPDATE notification_outbox SET status='pending',next_attempt_at=CURRENT_TIMESTAMP WHERE status='sending'")
 outbox_task = asyncio.create_task(outbox_worker(), name='notification-outbox-worker')
 logging.info('Starting Telegram polling; registered update types: %s', dp.resolve_used_update_types())
 try:
  await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
 finally:
  outbox_task.cancel()
  try: await outbox_task
  except asyncio.CancelledError: pass
  await runner.cleanup()
  await dp.storage.close()
  d.close()
  await bot.session.close()

if __name__=='__main__': asyncio.run(main())