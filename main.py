import logging
import time
import json
import os
import random
import threading
import atexit
from datetime import datetime, timedelta
from functools import wraps
from typing import Dict, Any, List, Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import (Application, CommandHandler, MessageHandler, filters,
                           ConversationHandler, CallbackQueryHandler, ContextTypes)

# ─── НАСТРОЙКИ ───────────────────────────────────────────────────────────────
BOT_NAME        = "MMMillion Work"
MIN_WITHDRAWAL  = 30.0
REFERRAL_L1     = 0.07
REFERRAL_L2     = 0.02
DATABASE_FILE   = 'bot_database.json'
MAX_TEXTS       = 10
OWNER_ID        = 8434813604

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── ПЛАТФОРМЫ ───────────────────────────────────────────────────────────────
# Уникальные внутренние ключи (на английском для показа пользователям)
ALL_PLATFORMS = [
    'Yandex Maps',
    'Google Maps',
    'Yandex Browser',
    'Yandex Services',
    'Avito',
    '2GIS',
    'Yandex Rating',
    'VK',
    'Flamp',
    'Prodoctorov',
]

# Какие платформы "недоступны" (показываем сообщение)
UNAVAILABLE_PLATFORMS = {'Avito', 'VK', 'Flamp', 'Prodoctorov'}

# Кулдауны в днях (0 = без кулдауна)
PLATFORM_COOLDOWNS = {
    'Yandex Maps':     4,
    'Google Maps':     2,
    'Yandex Browser':  1,   # следующий день (24ч)
    'Yandex Services': 1,   # следующий день (24ч)
    'Avito':           7,
    '2GIS':            2,
    'Yandex Rating':   3,
    'VK':              0,
    'Flamp':           0,
    'Prodoctorov':     0,
}

# Флаг «задание на следующий день» (нельзя в тот же день)
NEXT_DAY_PLATFORMS = {'Yandex Browser', 'Yandex Services'}

# Воркфлоу по платформам
# full:    account -> text -> photo -> final
# no_acc:  text -> photo -> final        (без проверки аккаунта, инструкция сразу)
# rating:  final only                    (только финальная проверка, инструкция сразу)
PLATFORM_FLOW = {
    'Yandex Maps':     'full',
    'Google Maps':     'no_acc',
    'Yandex Browser':  'full',
    'Yandex Services': 'full',
    'Avito':           'full',
    '2GIS':            'no_acc',
    'Yandex Rating':   'rating',
    'VK':              'full',
    'Flamp':           'full',
    'Prodoctorov':     'full',
}

# ─── СОСТОЯНИЯ ───────────────────────────────────────────────────────────────
WITHDRAWAL_AMOUNT, WITHDRAWAL_BANK, WITHDRAWAL_DETAILS = range(3)
TASK_PLATFORM, TASK_STEP_1_SCREEN = range(4, 6)

ADMIN_MAIN, ADMIN_ADD_TASK_PLATFORM, ADMIN_ADD_TASK_LINK, ADMIN_ADD_TASK_PRICE = range(10, 14)
ADMIN_ADD_TASK_INSTRUCTION, ADMIN_ADD_TASK_DAILY_LIMIT, ADMIN_TASK_MANAGEMENT  = range(14, 17)
ADMIN_TASK_STATS, ADMIN_PLATFORM_STATS                                          = range(17, 19)
ADMIN_ADD_TEXTS_COUNT, ADMIN_ADD_TEXT_CONTENT                                   = range(19, 21)
ADMIN_MANAGE_SUBADMINS, ADMIN_ADD_SUBADMIN_USERNAME                             = range(21, 23)
ADMIN_ADD_TASK_SLOTS                                                             = 23
EDIT_TASK_FIELD                                                                  = 24
ADMIN_SUBADMIN_PERIOD                                                            = 25
ADMIN_SUBADMIN_CUSTOM_DAYS                                                       = 26
ADMIN_SUBADMIN_EDIT                                                              = 27
ADMIN_CHANNEL_MGMT                                                               = 28
ADMIN_ADD_CHANNEL                                                                = 29

SUBADMIN_MAIN, SUBADMIN_ADD_TASK_PLATFORM, SUBADMIN_ADD_TASK_LINK               = range(40, 43)
SUBADMIN_ADD_TASK_PRICE, SUBADMIN_ADD_TASK_INSTRUCTION, SUBADMIN_ADD_TASK_DAILY_LIMIT = range(43, 46)
SUBADMIN_ADD_TASK_SLOTS, SUBADMIN_ADD_TEXTS_COUNT, SUBADMIN_ADD_TEXT_CONTENT    = range(46, 49)
SUBADMIN_TASK_MANAGEMENT, SUBADMIN_QUEUE                                         = range(49, 51)
SUBADMIN_EDIT_TASK_FIELD                                                         = 51

# ─── БАЗА ДАННЫХ ─────────────────────────────────────────────────────────────
db: Dict[str, Any] = {
    'users': {},
    'admin_settings': {
        'platforms': ALL_PLATFORMS[:],
        'admin_ids': [7115294161, 8434813604, 6661055636],
        'sub_admins': {},        # {uid: {username, platforms:[], expires_at}}
        'task_counter': 0,
        'subscription_check': {  # настройки проверки подписки
            'enabled': False,
            'channels': [],      # [{id, title, invite_link}]
        },
    },
    'tasks': {},
    'platform_tasks': {p: [] for p in ALL_PLATFORMS},
    'platform_task_index': {p: 0 for p in ALL_PLATFORMS},  # round-robin указатель
    'active_tasks': {},
    'admin_queue': [],
    'approved_reviews': [],      # история одобренных отзывов
    'withdrawal_requests': [],
    'user_cooldowns': {},
    'user_daily_stats': {},
    'task_daily_stats': {},
    'platform_daily_stats': {},
    'user_remarks': {},
}

_db_lock = threading.Lock()

# ─── УТИЛИТЫ БД ──────────────────────────────────────────────────────────────
def _try_int(k):
    try:
        return int(k)
    except (ValueError, TypeError):
        return k

def convert_keys_to_int(d: Dict) -> Dict:
    return {_try_int(k): v for k, v in d.items()}

def convert_user_ids_in_nested(data):
    if not isinstance(data, dict):
        return data
    result = {}
    for k, v in data.items():
        nk = _try_int(k)
        result[nk] = convert_user_ids_in_nested(v) if isinstance(v, dict) else v
    return result

def save_database():
    with _db_lock:
        try:
            tmp = DATABASE_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(db, f, ensure_ascii=False, indent=2, default=str)
            os.replace(tmp, DATABASE_FILE)
        except Exception as e:
            logger.error(f"Ошибка сохранения БД: {e}")

def load_database():
    global db
    try:
        if not os.path.exists(DATABASE_FILE):
            save_database()
            return
        with open(DATABASE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        data = convert_user_ids_in_nested(data)

        db['users']            = data.get('users', {})
        db['admin_settings']   = data.get('admin_settings', db['admin_settings'])
        db['tasks']            = {_try_int(k): v for k, v in data.get('tasks', {}).items()}
        db['platform_tasks']   = data.get('platform_tasks', db['platform_tasks'])
        db['platform_task_index'] = data.get('platform_task_index', {p: 0 for p in ALL_PLATFORMS})
        db['active_tasks']     = data.get('active_tasks', {})
        db['admin_queue']      = data.get('admin_queue', [])
        db['withdrawal_requests'] = data.get('withdrawal_requests', [])
        db['user_daily_stats'] = data.get('user_daily_stats', {})
        db['task_daily_stats'] = {_try_int(k): v for k, v in data.get('task_daily_stats', {}).items()}
        db['platform_daily_stats'] = data.get('platform_daily_stats', {})
        db['user_remarks']     = data.get('user_remarks', {})

        # миграция: sub_admin_ids -> sub_admins
        if 'sub_admin_ids' in db['admin_settings'] and 'sub_admins' not in db['admin_settings']:
            db['admin_settings']['sub_admins'] = {
                uid: {'username': str(uid), 'platforms': ALL_PLATFORMS[:], 'expires_at': None}
                for uid in db['admin_settings']['sub_admin_ids']
            }
        if 'sub_admins' not in db['admin_settings']:
            db['admin_settings']['sub_admins'] = {}
        if 'subscription_check' not in db['admin_settings']:
            db['admin_settings']['subscription_check'] = {'enabled': False, 'channels': []}

        # заполняем отсутствующие платформы
        for p in ALL_PLATFORMS:
            db['platform_tasks'].setdefault(p, [])
            db['platform_task_index'].setdefault(p, 0)

        logger.info(f"БД загружена: {len(db['users'])} users, {len(db['tasks'])} tasks")
    except Exception as e:
        logger.error(f"Ошибка загрузки БД: {e}")

# ─── ПОЛЬЗОВАТЕЛИ ────────────────────────────────────────────────────────────
def find_user(uid):
    uid = int(uid)
    if uid in db['users']:
        return uid, db['users'][uid]
    s = str(uid)
    if s in db['users']:
        return uid, db['users'][s]
    return None, None

def get_or_create_user(uid: int, username: str, referrer_id: int = None):
    uid = int(uid)
    found, u = find_user(uid)
    if found:
        return db['users'][found]
    u = {
        'id': uid, 'username': username, 'balance': 0.0,
        'tasks_done': 0, 'referrer_id': referrer_id,
        'task_history': [], 'withdrawal_history': [],
        'last_task_time': {}, 'referrals': [],
    }
    db['users'][uid] = u
    if referrer_id:
        ref_found, ref = find_user(referrer_id)
        if ref_found and uid not in ref.get('referrals', []):
            ref['referrals'].append(uid)
    save_database()
    return u

def update_user_balance(uid: int, amount: float):
    found, u = find_user(uid)
    if not found:
        return False
    u['balance'] = round(u['balance'] + amount, 2)
    return True

# ─── ЗАДАНИЯ ─────────────────────────────────────────────────────────────────
def get_today_date() -> str:
    return datetime.now().strftime('%Y-%m-%d')

def is_same_day(ts: float) -> bool:
    return datetime.fromtimestamp(ts).date() == datetime.now().date()

def is_next_day_allowed(uid: int, platform: str) -> bool:
    """Для платформ с NEXT_DAY — проверяем что последнее задание было НЕ сегодня"""
    if is_any_admin(int(uid)):
        return True
    found, u = find_user(uid)
    if not found:
        return True
    last = u.get('last_task_time', {}).get(platform, 0)
    if last == 0:
        return True
    return not is_same_day(last)

def is_user_on_cooldown(uid: int, platform: str) -> bool:
    if is_any_admin(int(uid)):
        return False
    found, u = find_user(uid)
    if not found:
        return False
    last = u.get('last_task_time', {}).get(platform, 0)
    if last == 0:
        return False
    days = PLATFORM_COOLDOWNS.get(platform, 0)
    if days == 0:
        return False
    return time.time() - last < days * 86400

def get_cooldown_remaining(uid: int, platform: str) -> str:
    found, u = find_user(uid)
    if not found:
        return '?'
    last = u.get('last_task_time', {}).get(platform, 0)
    days = PLATFORM_COOLDOWNS.get(platform, 0)
    secs_left = days * 86400 - (time.time() - last)
    if secs_left <= 0:
        return '0'
    d = int(secs_left // 86400)
    h = int((secs_left % 86400) // 3600)
    m = int((secs_left % 3600) // 60)
    if d > 0:
        return f"{d}д {h}ч {m}м"
    return f"{h}ч {m}м"

def can_user_do_task_today(uid: int, task_id: int) -> bool:
    today = get_today_date()
    stats = db['user_daily_stats'].get(uid, {}).get(today, {})
    return stats.get(str(task_id), 0) == 0

def get_next_task_for_platform(uid: int, platform: str):
    """Round-robin: возвращает следующее доступное задание для платформы"""
    task_ids = db['platform_tasks'].get(platform, [])
    if not task_ids:
        return None

    today = get_today_date()
    n = len(task_ids)
    start_idx = db['platform_task_index'].get(platform, 0) % n

    for offset in range(n):
        idx = (start_idx + offset) % n
        tid = task_ids[idx]
        task = db['tasks'].get(tid)
        if not task:
            continue
        if not task.get('enabled', True):
            continue
        slots = task.get('slots', 0)
        if slots > 0 and task.get('slots_taken', 0) >= slots:
            continue
        if not can_user_do_task_today(uid, tid):
            continue
        daily_limit = task.get('daily_limit', 0)
        if daily_limit > 0:
            day_count = db['task_daily_stats'].get(tid, {}).get(today, 0)
            if day_count >= daily_limit:
                continue
        # нашли — сдвигаем указатель
        db['platform_task_index'][platform] = (idx + 1) % n
        return task

    return None

def increment_task_stats(uid: int, task_id: int, platform: str):
    today = get_today_date()
    uid = int(uid)
    db['user_daily_stats'].setdefault(uid, {}).setdefault(today, {})[str(task_id)] = \
        db['user_daily_stats'][uid][today].get(str(task_id), 0) + 1
    db['task_daily_stats'].setdefault(task_id, {})[today] = \
        db['task_daily_stats'][task_id].get(today, 0) + 1
    db['platform_daily_stats'].setdefault(platform, {})[today] = \
        db['platform_daily_stats'][platform].get(today, 0) + 1

def get_task_daily_stats(task_id: int) -> Dict:
    today = get_today_date()
    s = db['task_daily_stats'].get(task_id, {})
    return {'today': s.get(today, 0), 'total': sum(s.values())}

def get_platform_daily_stats(platform: str) -> Dict:
    today = get_today_date()
    s = db['platform_daily_stats'].get(platform, {})
    return {'today': s.get(today, 0), 'total': sum(s.values())}

def get_random_text_for_task(task_id: int) -> str:
    task = db['tasks'].get(task_id, {})
    texts = task.get('texts', [])
    if not texts:
        return ''
    return random.choice(texts)

def complete_task(uid: int, task_data: Dict) -> bool:
    uid = int(uid)
    found, u = find_user(uid)
    if not found:
        return False
    full = db['tasks'].get(task_data.get('task_id'))
    if not full:
        return False
    task_id = full['id']
    platform = full['platform']
    price = full['price']
    update_user_balance(uid, price)
    u['tasks_done'] += 1
    u['last_task_time'][platform] = time.time()
    u['task_history'].append({'task_id': task_id, 'platform': platform, 'price': price, 'timestamp': int(time.time())})
    increment_task_stats(uid, task_id, platform)
    # рефералы
    r1 = u.get('referrer_id')
    if r1 and r1 in db['users']:
        update_user_balance(r1, price * REFERRAL_L1)
        r2 = db['users'][r1].get('referrer_id')
        if r2 and r2 in db['users']:
            update_user_balance(r2, price * REFERRAL_L2)
    if uid in db['active_tasks']:
        del db['active_tasks'][uid]
    save_database()
    return True

# ─── ПРАВА ───────────────────────────────────────────────────────────────────
def is_owner(uid: int) -> bool:
    return int(uid) == OWNER_ID

def is_full_admin(uid: int) -> bool:
    return int(uid) in db['admin_settings']['admin_ids']

def is_sub_admin(uid: int) -> bool:
    uid = int(uid)
    sa = db['admin_settings'].get('sub_admins', {})
    # ключи могут быть int или str после загрузки из JSON
    info = sa.get(uid) or sa.get(str(uid))
    if not info:
        return False
    exp = info.get('expires_at')
    if exp and time.time() > exp:
        return False
    return True

def is_any_admin(uid: int) -> bool:
    return is_full_admin(uid) or is_sub_admin(uid)

def get_subadmin_platforms(uid: int) -> List[str]:
    """Возвращает список платформ доступных суб-админу"""
    uid = int(uid)
    sa = db['admin_settings'].get('sub_admins', {})
    info = sa.get(uid) or sa.get(str(uid)) or {}
    return info.get('platforms', [])

def subadmin_can_platform(uid: int, platform: str) -> bool:
    if is_full_admin(uid):
        return True
    return platform in get_subadmin_platforms(uid)

def admin_required(func):
    @wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        if not is_full_admin(update.effective_user.id):
            await update.message.reply_text("Нет доступа.")
            return
        return await func(update, context, *args, **kwargs)
    return wrapped

def sub_admin_required(func):
    @wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        if not is_sub_admin(update.effective_user.id):
            await update.message.reply_text("Нет доступа.")
            return
        return await func(update, context, *args, **kwargs)
    return wrapped

# ─── ПРОВЕРКА ПОДПИСКИ ───────────────────────────────────────────────────────
async def check_user_subscriptions(bot, uid: int) -> List[Dict]:
    """Возвращает список каналов, на которые пользователь НЕ подписан"""
    sc = db['admin_settings'].get('subscription_check', {})
    if not sc.get('enabled'):
        return []
    not_subscribed = []
    for ch in sc.get('channels', []):
        try:
            member = await bot.get_chat_member(ch['id'], uid)
            if member.status in ('left', 'kicked'):
                not_subscribed.append(ch)
        except Exception:
            not_subscribed.append(ch)
    return not_subscribed

def get_subscription_keyboard(missing: List[Dict]) -> InlineKeyboardMarkup:
    rows = []
    for ch in missing:
        rows.append([InlineKeyboardButton(f"📢 {ch['title']}", url=ch['invite_link'])])
    rows.append([InlineKeyboardButton("✅ Я подписался", callback_data="check_sub")])
    return InlineKeyboardMarkup(rows)

# ─── КЛАВИАТУРЫ ──────────────────────────────────────────────────────────────
main_keyboard = ReplyKeyboardMarkup(
    [['Профиль', 'Выполнить задание'], ['Баланс', 'Помощь']],
    resize_keyboard=True
)

def get_min_price_for_platform(platform: str):
    task_ids = db['platform_tasks'].get(platform, [])
    prices = []
    for tid in task_ids:
        t = db['tasks'].get(tid)
        if t and t.get('enabled', True):
            slots = t.get('slots', 0)
            if slots > 0 and t.get('slots_taken', 0) >= slots:
                continue
            prices.append(t['price'])
    return min(prices) if prices else None

def get_platform_keyboard(uid: int = None):
    """Клавиатура платформ. Для суб-админов показываем только доступные."""
    rows = []
    for p in ALL_PLATFORMS:
        if p in UNAVAILABLE_PLATFORMS:
            continue
        min_price = get_min_price_for_platform(p)
        label = f"{p} — от {min_price:.0f}₽" if min_price is not None else p
        btn = InlineKeyboardButton(label, callback_data=f"platform_{p}")
        rows.append([btn])
    return InlineKeyboardMarkup(rows)

def get_admin_keyboard():
    final_count = sum(1 for i in db['admin_queue'] if i.get('type') == 'FINAL_APPROVAL')
    final_label = f"✅ Финальные проверки ({final_count})" if final_count else "✅ Финальные проверки"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 Управление заданиями", callback_data="admin_manage_tasks")],
        [InlineKeyboardButton("➕ Добавить задание", callback_data="admin_add_task")],
        [InlineKeyboardButton("📊 Статистика по заданиям", callback_data="admin_task_stats")],
        [InlineKeyboardButton("📈 Статистика по платформам", callback_data="admin_platform_stats")],
        [InlineKeyboardButton("⏳ Очередь проверок", callback_data="admin_queue")],
        [InlineKeyboardButton(final_label, callback_data="admin_final_queue")],
        [InlineKeyboardButton("📋 Прошедшие отзывы", callback_data="admin_approved_reviews")],
        [InlineKeyboardButton("👥 Управление суб-админами", callback_data="admin_manage_subadmins")],
        [InlineKeyboardButton("📢 Настройка подписки", callback_data="admin_channels")],
        [InlineKeyboardButton("❌ Выйти", callback_data="admin_exit")],
    ])

def get_task_management_keyboard():
    rows = [[InlineKeyboardButton(f"📋 {p}", callback_data=f"manage_platform_{p}")] for p in ALL_PLATFORMS]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
    return InlineKeyboardMarkup(rows)

def get_tasks_for_platform_keyboard(platform: str):
    task_ids = db['platform_tasks'].get(platform, [])
    rows = []
    for tid in task_ids:
        task = db['tasks'].get(tid)
        if task:
            enabled = task.get('enabled', True)
            slots = task.get('slots', 0)
            st = task.get('slots_taken', 0)
            si = f"{st}/{slots}" if slots > 0 else f"{st}/∞"
            status = "🟢" if enabled else "🔴"
            rows.append([InlineKeyboardButton(
                f"{status} ID:{tid} — {task['price']}₽ | {si}",
                callback_data=f"edit_task_{tid}"
            )])
    if not rows:
        rows.append([InlineKeyboardButton("📭 Заданий нет", callback_data="none")])
    rows.append([InlineKeyboardButton("➕ Добавить задание", callback_data=f"add_to_platform_{platform}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_manage_tasks")])
    return InlineKeyboardMarkup(rows)

def get_admin_platform_keyboard():
    rows = [[InlineKeyboardButton(p, callback_data=f"admin_platform_{p}")] for p in ALL_PLATFORMS]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
    return InlineKeyboardMarkup(rows)

def get_sa_platform_keyboard(uid: int):
    """Клавиатура платформ для суб-админа при добавлении задания"""
    allowed = get_subadmin_platforms(uid)
    rows = [[InlineKeyboardButton(p, callback_data=f"admin_platform_{p}")] for p in allowed if p in ALL_PLATFORMS]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")])
    return InlineKeyboardMarkup(rows)

def get_texts_keyboard(cur: int, total: int):
    rows = []
    if cur < total:
        rows.append([InlineKeyboardButton(f"📝 Текст {cur+1}/{total}", callback_data="none")])
        rows.append([InlineKeyboardButton("⏭ Пропустить", callback_data="skip_text")])
    else:
        rows.append([InlineKeyboardButton("✅ Завершить", callback_data="finish_texts")])
    rows.append([InlineKeyboardButton("❌ Отменить", callback_data="cancel_task_creation")])
    return InlineKeyboardMarkup(rows)

def get_task_edit_keyboard(task_id: int, sa: bool = False) -> InlineKeyboardMarkup:
    task = db['tasks'].get(task_id, {})
    enabled = task.get('enabled', True)
    slots = task.get('slots', 0)
    st = task.get('slots_taken', 0)
    si = f"{st}/{slots}" if slots > 0 else f"{st}/∞"
    toggle = "🔴 Выключить" if enabled else "🟢 Включить"
    pfx = "sa_" if sa else ""
    platform = task.get('platform', '')
    back_cb = "sa_my_tasks" if sa else f"manage_platform_{platform}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 Оплата", callback_data=f"{pfx}edit_price_{task_id}"),
         InlineKeyboardButton("📝 Инструкция", callback_data=f"{pfx}edit_instruction_{task_id}")],
        [InlineKeyboardButton("🖼 Фото инструкции", callback_data=f"{pfx}edit_photo_{task_id}"),
         InlineKeyboardButton("🔗 Ссылка", callback_data=f"{pfx}edit_link_{task_id}")],
        [InlineKeyboardButton(f"🎰 Слоты ({si})", callback_data=f"{pfx}edit_slots_{task_id}"),
         InlineKeyboardButton(toggle, callback_data=f"{pfx}edit_toggle_{task_id}")],
        [InlineKeyboardButton("📄 Тексты", callback_data=f"{pfx}edit_texts_{task_id}"),
         InlineKeyboardButton("❌ Удалить", callback_data=f"{pfx}del_task_{task_id}")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=back_cb)],
    ])

def get_subadmin_keyboard():
    final_count = sum(1 for i in db['admin_queue'] if i.get('type') == 'FINAL_APPROVAL')
    final_label = f"✅ Финальные проверки ({final_count})" if final_count else "✅ Финальные проверки"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить задание", callback_data="sa_add_task")],
        [InlineKeyboardButton("📋 Мои задания", callback_data="sa_my_tasks")],
        [InlineKeyboardButton("⏳ Очередь проверок", callback_data="sa_queue")],
        [InlineKeyboardButton(final_label, callback_data="sa_final_queue")],
        [InlineKeyboardButton("📋 Прошедшие отзывы", callback_data="sa_approved_reviews")],
        [InlineKeyboardButton("❌ Выйти", callback_data="sa_exit")],
    ])

def make_review_keyboard(idx: int, item_type: str = '') -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✅ Одобрить", callback_data=f"rev_approve_{idx}"),
         InlineKeyboardButton("❌ Отклонить", callback_data=f"rev_reject_{idx}")],
        [InlineKeyboardButton("⛔ Отказаться от аккаунта", callback_data=f"rev_ban_{idx}")],
    ]
    if item_type == 'FINAL_APPROVAL':
        rows.insert(1, [InlineKeyboardButton("🚫 Не прошёл платформу", callback_data=f"rev_platform_fail_{idx}")])
    return InlineKeyboardMarkup(rows)

# ─── УВЕДОМЛЕНИЯ ПРОВЕРОК ────────────────────────────────────────────────────
def get_task_subadmin(task_id: int) -> Optional[int]:
    task = db['tasks'].get(task_id)
    if not task:
        return None
    cb = task.get('created_by')
    if cb and is_sub_admin(cb):
        return cb
    return None

async def send_review_notification(bot, item: dict, idx: int):
    task_data = item.get('task_data', {})
    username  = item.get('username') or str(item.get('user_id', '?'))
    file_id   = item.get('file_id', '')
    review_text = item.get('review_text', '')
    task_id   = task_data.get('task_id')
    task_link = task_data.get('link', '—')

    type_labels = {
        'ACCOUNT_VERIFICATION': '🔍 Проверка аккаунта',
        'REVIEW_TEXT_CHECK':    '📝 Проверка текста',
        'REVIEW_PHOTO_CHECK':   '📸 Проверка скриншота',
        'FINAL_APPROVAL':       '✅ Финальная проверка',
    }
    caption = (
        f"{type_labels.get(item['type'], item['type'])}\n"
        f"👤 @{username}\n"
        f"📱 {task_data.get('platform','—')}\n"
        f"🔗 {task_link}\n"
        f"💰 {task_data.get('price',0):.2f}₽\n"
    )
    if review_text:
        caption += f"📄 Текст:\n{review_text}\n"

    keyboard = make_review_keyboard(idx, item['type'])
    recipients = list(db['admin_settings']['admin_ids'])
    sa = get_task_subadmin(task_id) if task_id else None
    if sa and sa not in recipients:
        recipients.append(sa)

    for rid in recipients:
        try:
            if file_id:
                await bot.send_photo(rid, photo=file_id, caption=caption, reply_markup=keyboard)
            else:
                await bot.send_message(rid, caption, reply_markup=keyboard)
        except Exception as e:
            logger.error(f"notify {rid}: {e}")

# ─── ПРОВЕРКИ ОДОБРЕНИЯ / ОТКЛОНЕНИЯ ─────────────────────────────────────────
_pending_reject: Dict[int, tuple] = {}  # admin_id -> (queue_idx, action)
_pending_photo_edit: Dict[int, int] = {}  # admin_id -> task_id (ожидание фото инструкции)

async def process_approve(bot, index: int) -> tuple:
    if index < 0 or index >= len(db['admin_queue']):
        return False, "Элемент не найден."
    item = db['admin_queue'][index]
    try:
        uid = int(item['user_id'])
    except Exception:
        return False, "Неверный user_id."
    found, _ = find_user(uid)
    if not found:
        get_or_create_user(uid, item.get('username') or str(uid))
    uid = int(uid)
    task_data = item['task_data']
    task_id   = task_data.get('task_id')
    platform  = task_data.get('platform', '')
    flow      = PLATFORM_FLOW.get(platform, 'full')

    if item['type'] == 'ACCOUNT_VERIFICATION':
        if uid in db['active_tasks']:
            db['active_tasks'][uid]['step'] = 'WAIT_REVIEW_TEXT'
        full = db['tasks'].get(task_id, {})
        instruction = full.get('instruction', '')
        instr_photo = full.get('instruction_photo', '')
        random_text = get_random_text_for_task(task_id)
        text_part = f"\n\n💬 Текст для публикации:\n{random_text}" if random_text else ""
        instr_part = f"\n\n📝 Инструкция:\n{instruction}" if instruction else ""
        user_msg = (
            f"✅ Аккаунт одобрен!\n"
            f"{instr_part}"
            f"\n\n🔗 Ссылка: {task_data.get('link','—')}"
            f"{text_part}\n\n"
            f"📝 Напишите текст отзыва и отправьте его боту.\n\n"
            f"👤 Ссылка на ваш профиль:\nhttps://yandex.ru/maps/profile/ugc/reviews"
        )
        try:
            if instr_photo:
                await bot.send_photo(uid, photo=instr_photo, caption=user_msg)
            else:
                await bot.send_message(uid, user_msg)
        except Exception as e:
            logger.error(e)
        db['admin_queue'].pop(index)
        save_database()
        return True, "✅ Аккаунт одобрен."

    elif item['type'] == 'REVIEW_TEXT_CHECK':
        if uid in db['active_tasks']:
            db['active_tasks'][uid]['step'] = 'WAIT_REVIEW_PHOTO'
        user_msg = (
            f"✅ Текст одобрен!\n\n"
            f"📸 Опубликуйте отзыв по ссылке: {task_data.get('link','—')}\n\n"
            f"После публикации пришлите скриншот опубликованного отзыва."
        )
        try:
            await bot.send_message(uid, user_msg)
        except Exception as e:
            logger.error(e)
        db['admin_queue'].pop(index)
        save_database()
        return True, "✅ Текст одобрен."

    elif item['type'] == 'REVIEW_PHOTO_CHECK':
        if uid in db['active_tasks']:
            db['active_tasks'][uid]['step'] = 'AWAITING_FINAL_APPROVAL'
        final_item = {
            'type': 'FINAL_APPROVAL', 'user_id': uid,
            'username': item.get('username'), 'file_id': item.get('file_id', ''),
            'task_data': task_data, 'timestamp': int(time.time()),
            'review_text': item.get('review_text', '')
        }
        db['admin_queue'].pop(index)
        db['admin_queue'].append(final_item)
        new_idx = len(db['admin_queue']) - 1
        user_msg = "✅ Скриншот получен!\n\n⏳ Ожидайте финальной проверки (2-3 дня)."
        try:
            await bot.send_message(uid, user_msg)
        except Exception as e:
            logger.error(e)
        save_database()
        await send_review_notification(bot, final_item, new_idx)
        return True, "✅ Скриншот одобрен, финальная проверка отправлена."

    elif item['type'] == 'FINAL_APPROVAL':
        ok = complete_task(uid, task_data)
        # Сохраняем в историю одобренных
        approved_entry = {
            'user_id': uid,
            'username': item.get('username'),
            'file_id': item.get('file_id', ''),
            'task_data': task_data,
            'review_text': item.get('review_text', ''),
            'timestamp': int(time.time()),
            'platform': task_data.get('platform', ''),
            'price': task_data.get('price', 0),
            'link': task_data.get('link', ''),
        }
        db.setdefault('approved_reviews', []).append(approved_entry)
        user_msg = (
            f"🎉 Задание выполнено!\n\n"
            f"💰 На ваш счёт начислено {task_data.get('price',0):.2f}₽\n\n"
            f"Спасибо за работу! Вы можете взять новое задание."
        ) if ok else "✅ Финальная проверка пройдена."
        try:
            await bot.send_message(uid, user_msg)
        except Exception as e:
            logger.error(e)
        db['admin_queue'].pop(index)
        save_database()
        return True, "✅ Задание завершено, деньги начислены."

    return False, "Неизвестный тип."

async def process_reject(bot, index: int, reason: str) -> tuple:
    if index < 0 or index >= len(db['admin_queue']):
        return False, "Элемент не найден."
    item = db['admin_queue'][index]
    try:
        uid = int(item['user_id'])
    except Exception:
        return False, "Неверный user_id."

    step_back = {
        'ACCOUNT_VERIFICATION': 'WAIT_ACCOUNT_SCREEN',
        'REVIEW_TEXT_CHECK':    'WAIT_REVIEW_TEXT',
        'REVIEW_PHOTO_CHECK':   'WAIT_REVIEW_PHOTO',
        'FINAL_APPROVAL':       'WAIT_REVIEW_PHOTO',
    }
    msg_back = {
        'ACCOUNT_VERIFICATION': f"❌ Скриншот аккаунта отклонён.\n📝 Причина: {reason}\n\nПришлите новый скриншот.",
        'REVIEW_TEXT_CHECK':    f"❌ Текст отзыва отклонён.\n📝 Причина: {reason}\n\nПришлите исправленный текст.",
        'REVIEW_PHOTO_CHECK':   f"❌ Скриншот отзыва отклонён.\n📝 Причина: {reason}\n\nПришлите новый скриншот.",
        'FINAL_APPROVAL':       f"❌ Финальная проверка не пройдена.\n📝 Причина: {reason}\n\nПришлите новый скриншот.",
    }
    step = step_back.get(item['type'], 'WAIT_ACCOUNT_SCREEN')
    if uid in db['active_tasks']:
        db['active_tasks'][uid]['step'] = step
    try:
        await bot.send_message(uid, msg_back.get(item['type'], f"❌ Отклонено: {reason}"))
    except Exception as e:
        logger.error(e)
    db['admin_queue'].pop(index)
    save_database()
    return True, "❌ Отклонено, пользователь уведомлён."

async def process_platform_fail(bot, index: int) -> tuple:
    if index < 0 or index >= len(db['admin_queue']):
        return False, "Элемент не найден."
    item = db['admin_queue'][index]
    uid = int(item['user_id'])
    platform = item['task_data'].get('platform', 'платформе')
    # вернуть слот
    _return_slot(uid)
    if uid in db['active_tasks']:
        del db['active_tasks'][uid]
    db['admin_queue'].pop(index)
    save_database()
    try:
        await bot.send_message(uid,
            f"😔 Ваш отзыв не прошёл проверку на платформе «{platform}».\n\n"
            f"Это произошло не по нашей вине. К сожалению, вознаграждение не начисляется.\n"
            f"Вы можете попробовать другое задание."
        )
    except Exception as e:
        logger.error(e)
    return True, "🚫 Отмечено как «не прошёл платформу»."

async def process_ban(bot, uid: int, reason: str, task_data: dict):
    _return_slot(uid)
    if uid in db['active_tasks']:
        del db['active_tasks'][uid]
    db['admin_queue'] = [it for it in db['admin_queue'] if int(it.get('user_id', 0)) != uid]
    save_database()
    try:
        await bot.send_message(uid,
            f"⛔ Наша модерация отказывается принимать ваш аккаунт.\n\n"
            f"📝 Причина: {reason}\n\n"
            f"Дальнейшее сотрудничество по данному аккаунту невозможно."
        )
    except Exception as e:
        logger.error(e)

def _return_slot(uid: int):
    active = db['active_tasks'].get(uid, {})
    tid = active.get('task_id')
    if tid and tid in db['tasks']:
        t = db['tasks'][tid]
        if t.get('slots_taken', 0) > 0:
            t['slots_taken'] -= 1

# ─── CALLBACK: КНОПКИ ПРОВЕРОК ───────────────────────────────────────────────
async def handle_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    aid = query.from_user.id
    if not is_any_admin(aid):
        return
    data = query.data

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    if data.startswith("rev_approve_"):
        idx = int(data.split("_")[-1])
        ok, msg = await process_approve(context.bot, idx)
        await query.message.reply_text(msg)

    elif data.startswith("rev_reject_"):
        idx = int(data.split("_")[-1])
        _pending_reject[aid] = (idx, 'reject')
        await query.message.reply_text("✏️ Напишите причину отклонения:")

    elif data.startswith("rev_platform_fail_"):
        idx = int(data.split("_")[-1])
        ok, msg = await process_platform_fail(context.bot, idx)
        await query.message.reply_text(msg)

    elif data.startswith("rev_ban_"):
        idx = int(data.split("_")[-1])
        _pending_reject[aid] = (idx, 'ban')
        await query.message.reply_text("✏️ Напишите причину отказа от аккаунта:")

async def handle_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE):
    aid = update.effective_user.id
    if aid not in _pending_reject:
        return
    idx, action = _pending_reject.pop(aid)
    reason = update.message.text.strip()

    if action == 'ban':
        item_uid = None
        if 0 <= idx < len(db['admin_queue']):
            item_uid = int(db['admin_queue'][idx].get('user_id', 0))
            task_data = db['admin_queue'][idx].get('task_data', {})
        if item_uid:
            await process_ban(context.bot, item_uid, reason, task_data)
        await update.message.reply_text("⛔ Аккаунт отклонён. Пользователь уведомлён.")
    else:
        ok, msg = await process_reject(context.bot, idx, reason)
        await update.message.reply_text(msg)

async def check_sub_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    missing = await check_user_subscriptions(context.bot, uid)
    if missing:
        await query.message.reply_text(
            "❌ Вы ещё не подписались на все каналы:",
            reply_markup=get_subscription_keyboard(missing)
        )
    else:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(
            "✅ Подписка подтверждена! Теперь вы можете пользоваться ботом.",
            reply_markup=main_keyboard
        )

# ─── СТАРТ ────────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ref_id = None
    if context.args and context.args[0].isdigit():
        ref_id = int(context.args[0])
        if ref_id == user.id:
            ref_id = None
    u = get_or_create_user(user.id, user.username or str(user.id), ref_id)

    # Проверка подписки
    missing = await check_user_subscriptions(context.bot, user.id)
    if missing:
        await update.message.reply_text(
            "👋 Добро пожаловать!\n\nДля использования бота необходимо подписаться:",
            reply_markup=get_subscription_keyboard(missing)
        )
        return

    await update.message.reply_text(
        f"👋 Добро пожаловать в {BOT_NAME}!\n\n"
        f"💰 Ваш баланс: {u['balance']:.2f}₽\n"
        f"🔧 Минимальный вывод: {MIN_WITHDRAWAL}₽\n\n"
        f"Поддержка: @m16el1n0",
        reply_markup=main_keyboard
    )

async def main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Главное меню:", reply_markup=main_keyboard)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ℹ️ Помощь:\n\n"
        "1. Нажмите «Выполнить задание»\n"
        "2. Выберите платформу\n"
        "3. Следуйте инструкциям\n"
        "4. Получите оплату\n\n"
        f"Минимальный вывод: {MIN_WITHDRAWAL}₽\n"
        "Реферальная программа: 7% (уровень 1) / 2% (уровень 2)\n\n"
        "Поддержка: @m16el1n0",
        reply_markup=main_keyboard
    )

async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    u = get_or_create_user(user.id, user.username or str(user.id))
    bot_username = (await context.bot.get_me()).username
    today = get_today_date()
    today_count = sum(db['user_daily_stats'].get(user.id, {}).get(today, {}).values())
    ref_link = f"https://t.me/{bot_username}?start={user.id}"
    await update.message.reply_text(
        f"👤 Профиль @{u.get('username','?')}\n\n"
        f"💰 Баланс: {u['balance']:.2f}₽\n"
        f"✅ Заданий выполнено: {u['tasks_done']}\n"
        f"📅 Сегодня: {today_count}\n"
        f"👥 Рефералов: {len(u.get('referrals',[]))}\n\n"
        f"🔗 Реф. ссылка: {ref_link}",
        reply_markup=main_keyboard
    )

async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    u = get_or_create_user(user.id, user.username or str(user.id))
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("💸 Вывести средства", callback_data="withdraw_start")]])
    await update.message.reply_text(
        f"💰 Ваш баланс: {u['balance']:.2f}₽\n"
        f"Минимальная сумма вывода: {MIN_WITHDRAWAL}₽",
        reply_markup=keyboard
    )
    return ConversationHandler.END

# ─── ВЫВОД СРЕДСТВ ────────────────────────────────────────────────────────────
async def withdraw_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()
        uid = query.from_user.id
    else:
        uid = update.effective_user.id
    found, u = find_user(uid)
    if not found or u['balance'] < MIN_WITHDRAWAL:
        msg = f"❌ Минимальная сумма вывода: {MIN_WITHDRAWAL}₽. Ваш баланс: {(u or {}).get('balance',0):.2f}₽"
        if query:
            await query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return ConversationHandler.END
    msg = f"Введите сумму вывода (от {MIN_WITHDRAWAL}₽, доступно {u['balance']:.2f}₽):"
    if query:
        await query.edit_message_text(msg)
    else:
        await update.message.reply_text(msg)
    return WITHDRAWAL_AMOUNT

async def withdraw_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    found, u = find_user(uid)
    try:
        amount = float(update.message.text.replace(',', '.'))
    except ValueError:
        await update.message.reply_text("Введите корректную сумму:")
        return WITHDRAWAL_AMOUNT
    if amount < MIN_WITHDRAWAL:
        await update.message.reply_text(f"Минимум {MIN_WITHDRAWAL}₽:")
        return WITHDRAWAL_AMOUNT
    if amount > u['balance']:
        await update.message.reply_text(f"Недостаточно средств. Баланс: {u['balance']:.2f}₽:")
        return WITHDRAWAL_AMOUNT
    context.user_data['withdraw_amount'] = amount
    await update.message.reply_text("Введите название банка:")
    return WITHDRAWAL_BANK

async def withdraw_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['withdraw_bank'] = update.message.text
    await update.message.reply_text("Введите номер карты/счёта:")
    return WITHDRAWAL_DETAILS

async def withdraw_details(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    found, u = find_user(uid)
    amount = context.user_data['withdraw_amount']
    bank   = context.user_data['withdraw_bank']
    details = update.message.text
    if not update_user_balance(uid, -amount):
        await update.message.reply_text("Ошибка. Попробуйте позже.")
        return ConversationHandler.END
    req = {'user_id': uid, 'username': u.get('username'), 'amount': amount,
           'bank': bank, 'details': details, 'timestamp': int(time.time()), 'status': 'pending'}
    db['withdrawal_requests'].append(req)
    u.setdefault('withdrawal_history', []).append(req)
    save_database()
    for aid in db['admin_settings']['admin_ids']:
        try:
            await context.bot.send_message(aid,
                f"💸 Запрос на вывод\n"
                f"👤 @{u.get('username','?')} (ID:{uid})\n"
                f"💰 {amount:.2f}₽\n"
                f"🏦 {bank}\n"
                f"💳 {details}"
            )
        except Exception:
            pass
    await update.message.reply_text(
        f"✅ Заявка на вывод {amount:.2f}₽ принята!\n"
        f"Обработка: 1-3 рабочих дня.", reply_markup=main_keyboard
    )
    return ConversationHandler.END

async def withdraw_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Вывод отменён.", reply_markup=main_keyboard)
    return ConversationHandler.END

# ─── ВЫПОЛНЕНИЕ ЗАДАНИЯ ──────────────────────────────────────────────────────
async def take_task_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    missing = await check_user_subscriptions(context.bot, uid)
    if missing:
        await update.message.reply_text(
            "Для выполнения заданий необходимо подписаться:",
            reply_markup=get_subscription_keyboard(missing)
        )
        return ConversationHandler.END
    if uid in db['active_tasks']:
        t = db['active_tasks'][uid]
        await update.message.reply_text(
            f"У вас есть активное задание!\n📱 {t['platform']} | 💰 {t['price']:.2f}₽\n\n"
            f"Завершите его или напишите /cancel для отмены."
        )
        return ConversationHandler.END
    await update.message.reply_text("📱 Выберите платформу:", reply_markup=get_platform_keyboard(uid))
    return TASK_PLATFORM

async def take_task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    missing = await check_user_subscriptions(context.bot, uid)
    if missing:
        await query.edit_message_text("Подпишитесь на каналы:", reply_markup=get_subscription_keyboard(missing))
        return ConversationHandler.END
    if uid in db['active_tasks']:
        t = db['active_tasks'][uid]
        await query.edit_message_text(
            f"У вас есть активное задание!\n📱 {t['platform']} | 💰 {t['price']:.2f}₽"
        )
        return ConversationHandler.END
    await query.edit_message_text("📱 Выберите платформу:", reply_markup=get_platform_keyboard(uid))
    return TASK_PLATFORM

async def select_platform(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    platform = query.data[len("platform_"):]
    uid = query.from_user.id

    if platform in UNAVAILABLE_PLATFORMS:
        await query.edit_message_text(
            f"⚠️ Платформа «{platform}» временно недоступна.\nПопробуйте другую.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="back_to_platforms")]])
        )
        return TASK_PLATFORM

    if is_user_on_cooldown(uid, platform):
        remaining = get_cooldown_remaining(uid, platform)
        await query.edit_message_text(
            f"⏳ Кулдаун на «{platform}»: ещё {remaining}."
        )
        return ConversationHandler.END

    if platform in NEXT_DAY_PLATFORMS and not is_next_day_allowed(uid, platform):
        await query.edit_message_text(
            f"⏳ На платформе «{platform}» задание можно выполнять только на следующий день."
        )
        return ConversationHandler.END

    task = get_next_task_for_platform(uid, platform)
    if not task:
        await query.edit_message_text(
            f"📭 На «{platform}» нет доступных заданий. Попробуйте позже."
        )
        return ConversationHandler.END

    # Занимаем слот
    full = db['tasks'].get(task['id'])
    if full:
        full['slots_taken'] = full.get('slots_taken', 0) + 1

    db['active_tasks'][uid] = {
        'platform': platform,
        'task_id': task['id'],
        'price': task['price'],
        'link': task.get('link', ''),
        'instruction': task.get('instruction', ''),
        'step': 'WAIT_ACCOUNT_SCREEN',
        'start_time': int(time.time()),
    }
    save_database()

    flow = PLATFORM_FLOW.get(platform, 'full')

    if flow == 'rating':
        # Только финальная проверка — инструкция сразу, просим скриншот видимости
        db['active_tasks'][uid]['step'] = 'WAIT_REVIEW_PHOTO'
        full = db['tasks'].get(task['id'], {})
        instruction = full.get('instruction', '')
        instr_photo  = full.get('instruction_photo', '')
        instr_part   = f"\n\n📝 Инструкция:\n{instruction}" if instruction else ""
        msg = (
            f"✅ Задание принято!\n\n"
            f"📱 {platform} | 💰 {task['price']:.2f}₽"
            f"{instr_part}\n\n"
            f"🔗 Ссылка: {task.get('link','—')}\n\n"
            f"📸 Пришлите скриншот, подтверждающий видимость отзыва."
        )
        if instr_photo:
            await query.edit_message_text("✅ Задание принято! Отправляю инструкцию...")
            await context.bot.send_photo(uid, photo=instr_photo, caption=msg)
        else:
            task_link_rating = task.get('link', '')
            open_btn_rating = None
            if task_link_rating and task_link_rating != '—':
                open_btn_rating = InlineKeyboardMarkup([
                    [InlineKeyboardButton("👤 Мой аккаунт", url="https://yandex.ru/maps/profile/ugc/reviews")]
                ])
            await query.edit_message_text(msg, reply_markup=open_btn_rating)
        return ConversationHandler.END

    elif flow == 'no_acc':
        # Без проверки аккаунта — инструкция + текст сразу, просим текст отзыва
        db['active_tasks'][uid]['step'] = 'WAIT_REVIEW_TEXT'
        full = db['tasks'].get(task['id'], {})
        instruction = full.get('instruction', '')
        instr_photo  = full.get('instruction_photo', '')
        random_text  = get_random_text_for_task(task['id'])
        instr_part   = f"\n\n📝 Инструкция:\n{instruction}" if instruction else ""
        text_part    = f"\n\n💬 Текст для публикации:\n{random_text}" if random_text else ""
        msg = (
            f"✅ Задание принято!\n\n"
            f"📱 {platform} | 💰 {task['price']:.2f}₽"
            f"{instr_part}"
            f"\n\n🔗 Ссылка: {task.get('link','—')}"
            f"{text_part}\n\n"
            f"📝 Напишите текст отзыва и отправьте его боту.\n\n"
            f"👤 Ссылка на ваш профиль:\nhttps://yandex.ru/maps/profile/ugc/reviews"
        )
        open_btn = None
        task_link_no_acc = task.get('link', '')
        if task_link_no_acc and task_link_no_acc != '—':
            open_btn = InlineKeyboardMarkup([
                [InlineKeyboardButton("👤 Мой аккаунт", url="https://yandex.ru/maps/profile/ugc/reviews")]
            ])
        if instr_photo:
            await query.edit_message_text("✅ Задание принято! Отправляю инструкцию...")
            await context.bot.send_photo(uid, photo=instr_photo, caption=msg, reply_markup=open_btn)
        else:
            await query.edit_message_text(msg, reply_markup=open_btn)
        return ConversationHandler.END

    else:
        # full — просим скриншот аккаунта
        msg = (
            f"✅ Задание принято!\n\n"
            f"📱 {platform} | 💰 {task['price']:.2f}₽\n\n"
            f"📸 Первый шаг: пришлите скриншот вашего аккаунта на этой платформе "
            f"(где виден никнейм и дата последнего отзыва)."
        )
        # Кнопка-ссылка на задание (если есть ссылка)
        task_link = task.get('link', '')
        if task_link and task_link != '—':
            open_btn = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"👤 Мой аккаунт", url="https://yandex.ru/maps/profile/ugc/reviews")]
            ])
            await query.edit_message_text(msg, reply_markup=open_btn)
        else:
            await query.edit_message_text(msg)
        return ConversationHandler.END

async def handle_task_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка скриншота аккаунта (первый шаг full-flow)"""
    uid = update.effective_user.id
    if uid not in db['active_tasks']:
        await update.message.reply_text("У вас нет активного задания.", reply_markup=main_keyboard)
        return ConversationHandler.END
    task = db['active_tasks'][uid]
    if task['step'] != 'WAIT_ACCOUNT_SCREEN':
        return
    if not update.message.photo:
        await update.message.reply_text("Пришлите скриншот (фото).")
        return
    file_id = update.message.photo[-1].file_id
    queue_item = {
        'type': 'ACCOUNT_VERIFICATION', 'user_id': uid,
        'username': update.effective_user.username,
        'file_id': file_id, 'task_data': task, 'timestamp': int(time.time()),
    }
    db['admin_queue'].append(queue_item)
    db['active_tasks'][uid]['step'] = 'AWAITING_ACCOUNT_APPROVAL'
    await update.message.reply_text("✅ Скриншот получен!\n⏳ Ожидайте проверки.")
    await send_review_notification(context.bot, queue_item, len(db['admin_queue']) - 1)
    save_database()

async def handle_review_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка скриншота опубликованного отзыва"""
    uid = update.effective_user.id
    if uid not in db['active_tasks']:
        return
    task = db['active_tasks'][uid]
    step = task.get('step', '')

    if step in ('AWAITING_ACCOUNT_APPROVAL', 'AWAITING_TEXT_APPROVAL',
                'AWAITING_PHOTO_APPROVAL', 'AWAITING_FINAL_APPROVAL'):
        await update.message.reply_text("⏳ Уже отправлено на проверку. Ожидайте.")
        return

    if step == 'WAIT_ACCOUNT_SCREEN':
        await handle_task_screen(update, context)
        return

    if step != 'WAIT_REVIEW_PHOTO':
        await update.message.reply_text("⏳ Сейчас скриншот не нужен. Следуйте инструкциям.")
        return

    file_id = update.message.photo[-1].file_id
    queue_item = {
        'type': 'REVIEW_PHOTO_CHECK', 'user_id': uid,
        'username': update.effective_user.username,
        'file_id': file_id, 'task_data': task,
        'review_text': task.get('review_text', ''),
        'timestamp': int(time.time()),
    }
    db['admin_queue'].append(queue_item)
    db['active_tasks'][uid]['step'] = 'AWAITING_PHOTO_APPROVAL'
    await update.message.reply_text("✅ Скриншот получен!\n⏳ Ожидайте проверки.")
    await send_review_notification(context.bot, queue_item, len(db['admin_queue']) - 1)
    save_database()

async def task_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid in db['active_tasks']:
        _return_slot(uid)
        del db['active_tasks'][uid]
        db['admin_queue'] = [it for it in db['admin_queue'] if int(it.get('user_id', 0)) != uid]
        save_database()
    await update.message.reply_text("✅ Задание отменено.", reply_markup=main_keyboard)
    return ConversationHandler.END

# ─── ОБРАБОТКА ТЕКСТА ────────────────────────────────────────────────────────
async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text

    # Если ждём причину отклонения от админа
    if uid in _pending_reject and is_any_admin(uid):
        await handle_reject_reason(update, context)
        return

    # Если ждём текст для редактирования задания (owner)
    if 'editing_task_id' in context.user_data and is_full_admin(uid):
        await handle_edit_task_field(update, context)
        return

    # Если ждём текст для редактирования задания (subadmin)
    if 'sa_editing_task_id' in context.user_data and is_sub_admin(uid):
        await handle_sa_edit_task_field(update, context)
        return

    # Обработка текста отзыва
    if uid in db['active_tasks']:
        task = db['active_tasks'][uid]
        step = task.get('step', '')

        if step == 'WAIT_REVIEW_TEXT':
            queue_item = {
                'type': 'REVIEW_TEXT_CHECK', 'user_id': uid,
                'username': update.effective_user.username,
                'review_text': text, 'task_data': task, 'timestamp': int(time.time()),
            }
            db['admin_queue'].append(queue_item)
            db['active_tasks'][uid]['step'] = 'AWAITING_TEXT_APPROVAL'
            db['active_tasks'][uid]['review_text'] = text
            await update.message.reply_text("✅ Текст получен!\n⏳ Ожидайте проверки.")
            await send_review_notification(context.bot, queue_item, len(db['admin_queue']) - 1)
            save_database()
            return

        if step in ('AWAITING_ACCOUNT_APPROVAL', 'AWAITING_TEXT_APPROVAL',
                    'AWAITING_PHOTO_APPROVAL', 'AWAITING_FINAL_APPROVAL'):
            await update.message.reply_text("⏳ Уже отправлено на проверку. Ожидайте.")
            return

    # Кнопки
    if text == 'Профиль':
        await profile(update, context)
    elif text == 'Баланс':
        await balance_command(update, context)
    elif text == 'Помощь':
        await help_command(update, context)
    elif text == 'Выполнить задание':
        await take_task_start(update, context)

# ─── ОБРАБОТЧИК ФОТО (для инструкций задания) ────────────────────────────────
async def handle_photo_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    # Фото инструкции для задания (ожидание от админа)
    if uid in _pending_photo_edit and is_any_admin(uid):
        task_id = _pending_photo_edit.pop(uid)
        task = db['tasks'].get(task_id)
        if task and update.message.photo:
            task['instruction_photo'] = update.message.photo[-1].file_id
            save_database()
            pfx = "sa_" if not is_full_admin(uid) else ""
            await update.message.reply_text(
                "✅ Фото инструкции сохранено!",
                reply_markup=get_task_edit_keyboard(task_id, sa=not is_full_admin(uid))
            )
        return

    # Иначе — скриншот отзыва
    await handle_review_photo(update, context)

# ─── ADMIN PANEL (OWNER / FULL ADMINS) ───────────────────────────────────────
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_full_admin(uid):
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END
    await update.message.reply_text("👑 Панель администратора:", reply_markup=get_admin_keyboard())
    return ADMIN_MAIN

async def admin_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid  = query.from_user.id
    data = query.data

    if not is_full_admin(uid):
        return ADMIN_MAIN

    # ── главное меню ──
    if data == "admin_back" or data == "admin_exit":
        if data == "admin_exit":
            await query.edit_message_text("Выход из панели.")
            return ConversationHandler.END
        await query.edit_message_text("👑 Панель администратора:", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN

    elif data == "admin_manage_tasks":
        await query.edit_message_text("Выберите платформу:", reply_markup=get_task_management_keyboard())
        return ADMIN_TASK_MANAGEMENT

    elif data == "admin_add_task":
        await query.edit_message_text("Выберите платформу для задания:", reply_markup=get_admin_platform_keyboard())
        return ADMIN_ADD_TASK_PLATFORM

    elif data == "admin_task_stats":
        return await show_task_stats(query, context)

    elif data == "admin_platform_stats":
        return await show_platform_stats(query, context)

    elif data == "admin_queue":
        return await show_admin_queue(query, context)

    elif data == "admin_final_queue":
        return await show_final_queue(query, context)

    elif data == "admin_approved_reviews":
        return await show_approved_reviews(query, context, is_subadmin=False)

    elif data.startswith("approved_platform_"):
        platform = data[len("approved_platform_"):]
        return await show_approved_platform(query, context, platform)

    elif data == "admin_manage_subadmins":
        return await show_subadmin_management(query, context)

    elif data == "admin_channels":
        return await show_channel_management(query, context)

    # ── задания конкретной платформы ──
    elif data.startswith("manage_platform_"):
        platform = data[len("manage_platform_"):]
        await query.edit_message_text(
            f"📋 Задания «{platform}»:",
            reply_markup=get_tasks_for_platform_keyboard(platform)
        )
        return ADMIN_TASK_MANAGEMENT

    elif data.startswith("add_to_platform_"):
        platform = data[len("add_to_platform_"):]
        context.user_data['admin_add_task_platform'] = platform
        await query.edit_message_text(f"🔗 Введите ссылку на объект ({platform}):")
        return ADMIN_ADD_TASK_LINK

    # ── редактирование задания ──
    elif data.startswith("edit_task_"):
        task_id = int(data[len("edit_task_"):])
        return await show_task_edit_menu(query, context, task_id)

    elif data.startswith("edit_toggle_"):
        task_id = int(data[len("edit_toggle_"):])
        t = db['tasks'].get(task_id)
        if t:
            t['enabled'] = not t.get('enabled', True)
            save_database()
        await query.edit_message_reply_markup(reply_markup=get_task_edit_keyboard(task_id))
        return ADMIN_TASK_MANAGEMENT

    elif data.startswith("edit_price_"):
        task_id = int(data[len("edit_price_"):])
        context.user_data['editing_task_id'] = task_id
        context.user_data['editing_field'] = 'price'
        await query.edit_message_text(f"💰 Введите новую оплату для ID:{task_id}:")
        return EDIT_TASK_FIELD

    elif data.startswith("edit_instruction_"):
        task_id = int(data[len("edit_instruction_"):])
        context.user_data['editing_task_id'] = task_id
        context.user_data['editing_field'] = 'instruction'
        await query.edit_message_text(f"📝 Введите новую инструкцию для ID:{task_id}:")
        return EDIT_TASK_FIELD

    elif data.startswith("edit_photo_"):
        task_id = int(data[len("edit_photo_"):])
        _pending_photo_edit[uid] = task_id
        await query.edit_message_text(f"🖼 Отправьте фото инструкции для ID:{task_id}:")
        return ADMIN_TASK_MANAGEMENT

    elif data.startswith("edit_link_"):
        task_id = int(data[len("edit_link_"):])
        context.user_data['editing_task_id'] = task_id
        context.user_data['editing_field'] = 'link'
        await query.edit_message_text(f"🔗 Введите новую ссылку для ID:{task_id}:")
        return EDIT_TASK_FIELD

    elif data.startswith("edit_slots_"):
        task_id = int(data[len("edit_slots_"):])
        context.user_data['editing_task_id'] = task_id
        context.user_data['editing_field'] = 'slots'
        t = db['tasks'].get(task_id, {})
        await query.edit_message_text(
            f"🎰 Текущие слоты: {t.get('slots_taken',0)}/{t.get('slots',0) or '∞'}\n"
            f"Введите новое количество (0 = ∞):"
        )
        return EDIT_TASK_FIELD

    elif data.startswith("edit_texts_"):
        task_id = int(data[len("edit_texts_"):])
        return await show_task_texts_menu(query, context, task_id)

    elif data.startswith("del_text_"):
        parts = data[len("del_text_"):].split("_")
        task_id, text_idx = int(parts[0]), int(parts[1])
        t = db['tasks'].get(task_id, {})
        texts = t.get('texts', [])
        if 0 <= text_idx < len(texts):
            texts.pop(text_idx)
            save_database()
        return await show_task_texts_menu(query, context, task_id)

    elif data.startswith("add_text_"):
        task_id = int(data[len("add_text_"):])
        context.user_data['editing_task_id'] = task_id
        context.user_data['editing_field'] = 'add_text'
        await query.edit_message_text(f"📄 Введите новый текст для ID:{task_id}:")
        return EDIT_TASK_FIELD

    elif data.startswith("edit_del_task_") or data.startswith("del_task_"):
        task_id = int(data.rsplit("_", 1)[-1])
        return await delete_task_confirmation(query, context, task_id)

    elif data.startswith("confirm_delete_"):
        task_id = int(data[len("confirm_delete_"):])
        return await delete_task_final(query, context, task_id)

    # ── управление суб-админами ──
    elif data == "sa_mgmt_add":
        await query.edit_message_text(
            "Введите @username или ID нового суб-админа:\n"
            "(Пользователь должен хотя бы раз запустить бота)"
        )
        return ADMIN_ADD_SUBADMIN_USERNAME

    elif data == "sa_mgmt_remove":
        return await show_subadmin_list_for_removal(query, context)

    elif data.startswith("sa_mgmt_edit_"):
        sa_uid = int(data[len("sa_mgmt_edit_"):])
        return await show_subadmin_edit(query, context, sa_uid)

    elif data.startswith("sa_mgmt_del_"):
        sa_uid = int(data[len("sa_mgmt_del_"):])
        db['admin_settings']['sub_admins'].pop(sa_uid, None)
        save_database()
        await query.edit_message_text(f"✅ Суб-админ {sa_uid} удалён.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_manage_subadmins")]]))
        return ADMIN_MANAGE_SUBADMINS

    elif data.startswith("sa_platform_toggle_"):
        parts = data[len("sa_platform_toggle_"):].split("_", 1)
        sa_uid, platform = int(parts[0]), parts[1]
        sa = db['admin_settings']['sub_admins'].get(sa_uid, {})
        plats = sa.get('platforms', [])
        if platform in plats:
            plats.remove(platform)
        else:
            plats.append(platform)
        sa['platforms'] = plats
        save_database()
        return await show_subadmin_edit(query, context, sa_uid)

    elif data.startswith("sa_period_"):
        # sa_period_{uid}_{days}
        parts = data[len("sa_period_"):].split("_", 1)
        sa_uid = int(parts[0])
        period = parts[1]
        context.user_data['pending_sa_uid'] = sa_uid
        if period == 'custom':
            await query.edit_message_text("Введите количество дней:")
            return ADMIN_SUBADMIN_CUSTOM_DAYS
        days = int(period)
        _set_subadmin_expiry(sa_uid, days)
        save_database()
        await query.edit_message_text(f"✅ Период установлен: {days} дней.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_manage_subadmins")]]))
        return ADMIN_MANAGE_SUBADMINS

    elif data == "admin_manage_subadmins":
        return await show_subadmin_management(query, context)

    # ── каналы ──
    elif data == "ch_toggle":
        sc = db['admin_settings']['subscription_check']
        sc['enabled'] = not sc.get('enabled', False)
        save_database()
        return await show_channel_management(query, context)

    elif data == "ch_add":
        await query.edit_message_text(
            "Введите ID канала или username (например: @mychannel или -1001234567890):\n\n"
            "Формат:\n<id или @username>|<название>|<ссылка для вступления>"
        )
        return ADMIN_ADD_CHANNEL

    elif data.startswith("ch_del_"):
        idx = int(data[len("ch_del_"):])
        channels = db['admin_settings']['subscription_check'].get('channels', [])
        if 0 <= idx < len(channels):
            channels.pop(idx)
            save_database()
        return await show_channel_management(query, context)

    elif data == "admin_channels":
        return await show_channel_management(query, context)

    # ── тексты при добавлении ──
    elif data == "skip_text":
        idx = context.user_data.get('admin_current_text_index', 0)
        total = context.user_data.get('admin_texts_count', 0)
        idx += 1
        context.user_data['admin_current_text_index'] = idx
        if idx >= total:
            return await finalize_task_creation(update, context)
        await query.edit_message_text(f"Введите текст №{idx+1}:", reply_markup=get_texts_keyboard(idx, total))
        return ADMIN_ADD_TEXT_CONTENT

    elif data == "finish_texts":
        return await finalize_task_creation(update, context)

    elif data == "cancel_task_creation":
        context.user_data.clear()
        await query.edit_message_text("❌ Создание задания отменено.", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN

    return ADMIN_MAIN

# ─── ДОБАВЛЕНИЕ ЗАДАНИЯ (OWNER) ──────────────────────────────────────────────
async def admin_select_platform(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "admin_back":
        await query.edit_message_text("👑 Панель:", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN
    platform = query.data[len("admin_platform_"):]
    context.user_data['admin_add_task_platform'] = platform
    await query.edit_message_text(f"🔗 Введите ссылку для «{platform}»:")
    return ADMIN_ADD_TASK_LINK

async def admin_add_task_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['admin_add_task_link'] = update.message.text.strip()
    await update.message.reply_text("💰 Введите оплату (₽):")
    return ADMIN_ADD_TASK_PRICE

async def admin_add_task_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = float(update.message.text.replace(',', '.'))
        assert price > 0
    except Exception:
        await update.message.reply_text("Введите корректную сумму:")
        return ADMIN_ADD_TASK_PRICE
    context.user_data['admin_add_task_price'] = price
    await update.message.reply_text("📝 Введите инструкцию (текст):")
    return ADMIN_ADD_TASK_INSTRUCTION

async def admin_add_task_instruction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['admin_add_task_instruction'] = update.message.text
    await update.message.reply_text("📅 Введите дневной лимит (0 = без лимита):")
    return ADMIN_ADD_TASK_DAILY_LIMIT

async def admin_add_task_daily_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        lim = int(update.message.text)
        assert lim >= 0
    except Exception:
        await update.message.reply_text("Введите число 0 или больше:")
        return ADMIN_ADD_TASK_DAILY_LIMIT
    context.user_data['admin_add_task_daily_limit'] = lim
    await update.message.reply_text("🎰 Введите количество слотов (0 = ∞):")
    return ADMIN_ADD_TASK_SLOTS

async def admin_add_task_slots(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        slots = int(update.message.text)
        assert slots >= 0
    except Exception:
        await update.message.reply_text("Введите число 0 или больше:")
        return ADMIN_ADD_TASK_SLOTS
    context.user_data['admin_add_task_slots'] = slots
    await update.message.reply_text(
        f"📄 Сколько текстов добавить? (0-{MAX_TEXTS})\n0 = без текстов"
    )
    return ADMIN_ADD_TEXTS_COUNT

async def admin_add_texts_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        n = int(update.message.text)
        assert 0 <= n <= MAX_TEXTS
    except Exception:
        await update.message.reply_text(f"Введите от 0 до {MAX_TEXTS}:")
        return ADMIN_ADD_TEXTS_COUNT
    context.user_data['admin_texts_count'] = n
    context.user_data['admin_texts_list'] = []
    context.user_data['admin_current_text_index'] = 0
    if n == 0:
        return await finalize_task_creation(update, context)
    await update.message.reply_text("Введите текст №1:", reply_markup=get_texts_keyboard(0, n))
    return ADMIN_ADD_TEXT_CONTENT

async def admin_add_text_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.text:
        return ADMIN_ADD_TEXT_CONTENT
    context.user_data.setdefault('admin_texts_list', []).append(update.message.text)
    idx = context.user_data.get('admin_current_text_index', 0) + 1
    context.user_data['admin_current_text_index'] = idx
    total = context.user_data.get('admin_texts_count', 0)
    if idx >= total:
        return await finalize_task_creation(update, context)
    await update.message.reply_text(f"Введите текст №{idx+1}:", reply_markup=get_texts_keyboard(idx, total))
    return ADMIN_ADD_TEXT_CONTENT

async def finalize_task_creation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    platform    = ud.get('admin_add_task_platform') or ud.get('sa_platform')
    link        = ud.get('admin_add_task_link') or ud.get('sa_link')
    price       = ud.get('admin_add_task_price') or ud.get('sa_price')
    instruction = ud.get('admin_add_task_instruction') or ud.get('sa_instruction')
    daily_limit = ud.get('admin_add_task_daily_limit') or ud.get('sa_daily_limit', 0)
    slots       = ud.get('admin_add_task_slots') or ud.get('sa_slots', 0)
    texts       = ud.get('admin_texts_list') or ud.get('sa_texts_list', [])
    creator_id  = update.effective_user.id if update.effective_user else None

    db['admin_settings']['task_counter'] += 1
    tid = db['admin_settings']['task_counter']
    task = {
        'id': tid, 'link': link, 'price': price,
        'instruction': instruction, 'instruction_photo': '',
        'platform': platform, 'daily_limit': daily_limit,
        'slots': slots, 'slots_taken': 0, 'enabled': True,
        'texts': texts,
        'created_by': creator_id if not is_full_admin(creator_id) else None,
    }
    db['tasks'][tid] = task
    db['platform_tasks'].setdefault(platform, []).append(tid)
    context.user_data.clear()
    save_database()

    msg = (
        f"✅ Задание создано!\n\n"
        f"📱 {platform} | ID:{tid}\n"
        f"💰 {price:.2f}₽ | 🎰 {slots or '∞'} слотов\n"
        f"📄 Текстов: {len(texts)}"
    )
    if hasattr(update, 'message') and update.message:
        await update.message.reply_text(msg, reply_markup=get_admin_keyboard() if is_full_admin(creator_id) else get_subadmin_keyboard())
    return ADMIN_MAIN if is_full_admin(creator_id) else SUBADMIN_MAIN

# ─── РЕДАКТИРОВАНИЕ ЗАДАНИЯ ──────────────────────────────────────────────────
async def show_task_edit_menu(query, context, task_id: int, sa: bool = False):
    task = db['tasks'].get(task_id)
    if not task:
        await query.answer("Задание не найдено!", show_alert=True)
        return ADMIN_TASK_MANAGEMENT
    enabled = task.get('enabled', True)
    slots = task.get('slots', 0); st = task.get('slots_taken', 0)
    si = f"{st}/{slots}" if slots else f"{st}/∞"
    texts_count = len(task.get('texts', []))
    has_photo = "✅" if task.get('instruction_photo') else "❌"
    msg = (
        f"✏️ Задание ID:{task_id}\n\n"
        f"📱 {task['platform']}\n"
        f"💰 {task['price']}₽\n"
        f"🔗 {task.get('link','—')[:60]}\n"
        f"🎰 Слоты: {si}\n"
        f"📄 Текстов: {texts_count}\n"
        f"🖼 Фото инструкции: {has_photo}\n"
        f"Статус: {'🟢 Включено' if enabled else '🔴 Выключено'}\n"
    )
    await query.edit_message_text(msg, reply_markup=get_task_edit_keyboard(task_id, sa=sa))
    return ADMIN_TASK_MANAGEMENT

async def show_task_texts_menu(query, context, task_id: int, sa: bool = False):
    task = db['tasks'].get(task_id)
    if not task:
        await query.answer("Не найдено!", show_alert=True)
        return ADMIN_TASK_MANAGEMENT
    texts = task.get('texts', [])
    pfx = "sa_" if sa else ""
    rows = []
    for i, t in enumerate(texts):
        rows.append([InlineKeyboardButton(f"❌ {i+1}. {t[:35]}...", callback_data=f"{pfx}del_text_{task_id}_{i}")])
    rows.append([InlineKeyboardButton("➕ Добавить текст", callback_data=f"{pfx}add_text_{task_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"{'sa_edit_' if sa else 'edit_task_'}{task_id}")])
    await query.edit_message_text(f"📄 Тексты ID:{task_id} ({len(texts)} шт.):", reply_markup=InlineKeyboardMarkup(rows))
    return ADMIN_TASK_MANAGEMENT

async def handle_edit_task_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    task_id = context.user_data.get('editing_task_id')
    field   = context.user_data.get('editing_field')
    task = db['tasks'].get(task_id)
    if not task or not field:
        await update.message.reply_text("Ошибка.", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN
    value = update.message.text.strip()
    if field == 'price':
        try: task['price'] = float(value.replace(',', '.')); msg = f"✅ Оплата: {task['price']}₽"
        except: await update.message.reply_text("Введите число:"); return EDIT_TASK_FIELD
    elif field == 'instruction':
        task['instruction'] = value; msg = "✅ Инструкция обновлена."
    elif field == 'link':
        task['link'] = value; msg = "✅ Ссылка обновлена."
    elif field == 'slots':
        try: task['slots'] = int(value); msg = f"✅ Слоты: {task['slots'] or '∞'}"
        except: await update.message.reply_text("Введите число:"); return EDIT_TASK_FIELD
    elif field == 'add_text':
        task.setdefault('texts', []).append(value); msg = f"✅ Текст добавлен ({len(task['texts'])} шт.)"
    else:
        msg = "Готово."
    context.user_data.pop('editing_task_id', None)
    context.user_data.pop('editing_field', None)
    save_database()
    await update.message.reply_text(msg, reply_markup=get_task_edit_keyboard(task_id))
    return ADMIN_TASK_MANAGEMENT

async def delete_task_confirmation(query, context, task_id: int):
    task = db['tasks'].get(task_id, {})
    await query.edit_message_text(
        f"❗ Удалить задание ID:{task_id} ({task.get('platform','?')} | {task.get('price',0)}₽)?\n\nЭто действие необратимо!",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Да, удалить", callback_data=f"confirm_delete_{task_id}"),
             InlineKeyboardButton("⬅️ Отмена", callback_data=f"edit_task_{task_id}")],
        ])
    )
    return ADMIN_TASK_MANAGEMENT

async def delete_task_final(query, context, task_id: int):
    task = db['tasks'].pop(task_id, None)
    if task:
        platform = task['platform']
        if task_id in db['platform_tasks'].get(platform, []):
            db['platform_tasks'][platform].remove(task_id)
        save_database()
    await query.edit_message_text(f"✅ Задание ID:{task_id} удалено.", reply_markup=get_task_management_keyboard())
    return ADMIN_TASK_MANAGEMENT

# ─── СТАТИСТИКА ──────────────────────────────────────────────────────────────
async def show_task_stats(query, context):
    today = get_today_date()
    msg = "📊 Статистика по заданиям:\n\n"
    for tid, task in db['tasks'].items():
        s = get_task_daily_stats(tid)
        msg += f"ID:{tid} | {task['platform']} | {task['price']}₽\nСегодня: {s['today']} | Всего: {s['total']}\n─────\n"
    if len(msg) > 4000:
        msg = msg[:4000] + "..."
    await query.edit_message_text(msg or "Нет данных.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")]]))
    return ADMIN_TASK_STATS

async def show_platform_stats(query, context):
    msg = "📈 Статистика по платформам:\n\n"
    for p in ALL_PLATFORMS:
        s = get_platform_daily_stats(p)
        cnt = len(db['platform_tasks'].get(p, []))
        msg += f"📱 {p}\nЗаданий: {cnt} | Сегодня: {s['today']} | Всего: {s['total']}\n─────\n"
    await query.edit_message_text(msg, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")]]))
    return ADMIN_PLATFORM_STATS

async def show_admin_queue(query, context):
    if not db['admin_queue']:
        await query.edit_message_text("📭 Очередь пуста.", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN
    await query.edit_message_text(
        f"⏳ Очередь: {len(db['admin_queue'])} шт.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")]])
    )
    for i, item in enumerate(db['admin_queue']):
        await send_review_notification(context.bot, item, i)
    return ADMIN_MAIN

async def show_final_queue(query, context):
    """Показывает только финальные проверки"""
    finals = [(i, item) for i, item in enumerate(db['admin_queue']) if item.get('type') == 'FINAL_APPROVAL']
    if not finals:
        await query.edit_message_text("📭 Нет финальных проверок.", reply_markup=get_admin_keyboard())
        return ADMIN_MAIN
    await query.edit_message_text(
        f"✅ Финальные проверки: {len(finals)} шт.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")]])
    )
    for i, item in finals:
        await send_review_notification(context.bot, item, i)
    return ADMIN_MAIN

async def show_approved_reviews(query, context, is_subadmin: bool = False):
    """Показывает историю прошедших отзывов по платформам"""
    reviews = db.get('approved_reviews', [])
    if not reviews:
        kb = get_subadmin_keyboard() if is_subadmin else get_admin_keyboard()
        await query.edit_message_text("📭 Прошедших отзывов пока нет.", reply_markup=kb)
        return ADMIN_MAIN

    # Группируем по платформам
    by_platform = {}
    for r in reviews:
        p = r.get('platform', '—')
        by_platform.setdefault(p, []).append(r)

    rows = []
    for p, items in by_platform.items():
        rows.append([InlineKeyboardButton(f"📱 {p} ({len(items)})", callback_data=f"approved_platform_{p}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back" if not is_subadmin else "sa_back")])
    await query.edit_message_text("📋 Прошедшие отзывы — выберите платформу:", reply_markup=InlineKeyboardMarkup(rows))
    return ADMIN_MAIN

async def show_approved_platform(query, context, platform: str):
    """Показывает прошедшие отзывы по конкретной платформе"""
    reviews = [r for r in db.get('approved_reviews', []) if r.get('platform') == platform]
    if not reviews:
        await query.edit_message_text("Нет отзывов для этой платформы.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_approved_reviews")]]))
        return ADMIN_MAIN
    await query.edit_message_text(
        f"📱 {platform} — {len(reviews)} отзывов:",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_approved_reviews")]])
    )
    # Отправляем последние 20
    for r in reviews[-20:]:
        uid = r.get('user_id')
        username = r.get('username')
        ts = r.get('timestamp', 0)
        dt = datetime.fromtimestamp(ts).strftime('%d.%m.%Y %H:%M') if ts else '—'
        review_text = r.get('review_text', '—')
        price = r.get('price', 0)
        link = r.get('link', '—')
        file_id = r.get('file_id', '')

        # Кнопка связи с исполнителем
        if username:
            contact_btn = InlineKeyboardButton(f"💬 @{username}", url=f"https://t.me/{username}")
        else:
            contact_btn = InlineKeyboardButton("💬 Написать", url=f"tg://user?id={uid}")

        caption = (
            f"✅ Отзыв прошёл!\n"
            f"👤 {'@' + username if username else f'ID:{uid}'}\n"
            f"🔗 {link}\n"
            f"📝 {review_text[:200]}\n"
            f"💰 {price:.2f}₽\n"
            f"📅 {dt}"
        )
        kb = InlineKeyboardMarkup([[contact_btn]])
        try:
            if file_id:
                await context.bot.send_photo(query.from_user.id, photo=file_id, caption=caption, reply_markup=kb)
            else:
                await context.bot.send_message(query.from_user.id, caption, reply_markup=kb)
        except Exception as e:
            logger.error(f"approved review send error: {e}")
    return ADMIN_MAIN

# ─── УПРАВЛЕНИЕ СУБ-АДМИНАМИ ─────────────────────────────────────────────────
def get_sa_display(sa_uid: int) -> str:
    """Возвращает @username суб-админа, подтягивая из db['users'] если нужно"""
    sa_uid = int(sa_uid)
    info = db['admin_settings'].get('sub_admins', {}).get(sa_uid, {})
    # Сначала смотрим в db['users'] — там всегда актуальный username
    found, u = find_user(sa_uid)
    if found and u.get('username') and not str(u['username']).isdigit():
        username = u['username']
        # Обновляем в sub_admins для консистентности
        if info:
            info['username'] = username
        return f"@{username}"
    # Fallback на сохранённый username в sub_admins
    stored = info.get('username', '')
    if stored and not str(stored).isdigit():
        return f"@{stored}"
    return f"ID:{sa_uid}"

async def show_subadmin_management(query, context):
    sas = db['admin_settings'].get('sub_admins', {})
    text = "👥 Суб-администраторы:\n\n"
    rows = []
    for uid, info in sas.items():
        exp = info.get('expires_at')
        exp_str = datetime.fromtimestamp(exp).strftime('%d.%m.%Y') if exp else "∞"
        plats_count = len(info.get('platforms', []))
        display = get_sa_display(uid)
        rows.append([InlineKeyboardButton(
            f"✏️ {display} | {plats_count} площ. | до {exp_str}",
            callback_data=f"sa_mgmt_edit_{uid}"
        )])
        text += f"{display} — до {exp_str}\n"
    if not rows:
        text += "Суб-админов нет.\n"
    rows.append([InlineKeyboardButton("➕ Добавить", callback_data="sa_mgmt_add")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
    return ADMIN_MANAGE_SUBADMINS

async def show_subadmin_list_for_removal(query, context):
    sas = db['admin_settings'].get('sub_admins', {})
    rows = []
    for uid, info in sas.items():
        display = get_sa_display(uid)
        rows.append([InlineKeyboardButton(f"❌ {display}", callback_data=f"sa_mgmt_del_{uid}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_manage_subadmins")])
    await query.edit_message_text("Выберите суб-админа для удаления:", reply_markup=InlineKeyboardMarkup(rows))
    return ADMIN_MANAGE_SUBADMINS

async def show_subadmin_edit(query, context, sa_uid: int):
    sas = db['admin_settings'].get('sub_admins', {})
    info = sas.get(sa_uid, {})
    allowed = info.get('platforms', [])
    exp = info.get('expires_at')
    exp_str = datetime.fromtimestamp(exp).strftime('%d.%m.%Y %H:%M') if exp else "Бессрочно"
    display = get_sa_display(sa_uid)
    rows = []
    for p in ALL_PLATFORMS:
        check = "✅" if p in allowed else "☐"
        rows.append([InlineKeyboardButton(f"{check} {p}", callback_data=f"sa_platform_toggle_{sa_uid}_{p}")])
    rows.append([
        InlineKeyboardButton("7 дней", callback_data=f"sa_period_{sa_uid}_7"),
        InlineKeyboardButton("30 дней", callback_data=f"sa_period_{sa_uid}_30"),
        InlineKeyboardButton("60 дней", callback_data=f"sa_period_{sa_uid}_60"),
        InlineKeyboardButton("Свой", callback_data=f"sa_period_{sa_uid}_custom"),
    ])
    rows.append([InlineKeyboardButton("❌ Удалить", callback_data=f"sa_mgmt_del_{sa_uid}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_manage_subadmins")])
    await query.edit_message_text(
        f"✏️ Суб-админ {display}\n"
        f"Срок: {exp_str}\n\n"
        f"Площадки ({len(allowed)}):",
        reply_markup=InlineKeyboardMarkup(rows)
    )
    return ADMIN_MANAGE_SUBADMINS

def _set_subadmin_expiry(sa_uid: int, days: int):
    sa = db['admin_settings']['sub_admins'].get(sa_uid, {})
    sa['expires_at'] = time.time() + days * 86400
    db['admin_settings']['sub_admins'][sa_uid] = sa

async def admin_add_subadmin_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return ADMIN_MANAGE_SUBADMINS
    text = update.message.text.strip().lstrip('@')

    new_uid = None
    username = text

    if text.isdigit():
        new_uid = int(text)
        # Пробуем найти username в базе пользователей
        found, u = find_user(new_uid)
        if found and u.get('username'):
            username = u['username']
        else:
            username = str(new_uid)
    else:
        # Ищем по username
        for uid, u in db['users'].items():
            uname = u.get('username', '')
            if uname and uname.lower() == text.lower():
                new_uid = int(uid)
                username = uname
                break

    if not new_uid:
        await update.message.reply_text(
            f"Пользователь @{text} не найден в базе.\n"
            f"Попросите его сначала запустить бота (/start), затем добавьте снова."
        )
        return ADMIN_MANAGE_SUBADMINS

    # Ещё раз подтягиваем актуальный username
    found, u = find_user(new_uid)
    if found and u.get('username'):
        username = u['username']

    if is_full_admin(new_uid):
        await update.message.reply_text("Этот пользователь уже полный админ.")
        return ADMIN_MANAGE_SUBADMINS

    db['admin_settings']['sub_admins'][new_uid] = {
        'username': username,
        'platforms': [],
        'expires_at': None,
    }
    save_database()

    await update.message.reply_text(
        f"✅ @{username} (ID:{new_uid}) добавлен как суб-админ!\n\n"
        f"Теперь выберите доступные площадки и установите срок через /admin → Управление суб-админами."
    )
    return ADMIN_MAIN

async def admin_subadmin_custom_days(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        days = int(update.message.text.strip())
        assert days > 0
    except Exception:
        await update.message.reply_text("Введите корректное количество дней:")
        return ADMIN_SUBADMIN_CUSTOM_DAYS
    sa_uid = context.user_data.get('pending_sa_uid')
    if sa_uid:
        _set_subadmin_expiry(sa_uid, days)
        save_database()
    await update.message.reply_text(f"✅ Срок установлен: {days} дней.")
    return ADMIN_MAIN

# ─── УПРАВЛЕНИЕ КАНАЛАМИ ─────────────────────────────────────────────────────
async def show_channel_management(query, context):
    sc = db['admin_settings']['subscription_check']
    enabled = sc.get('enabled', False)
    channels = sc.get('channels', [])
    toggle_label = "🔴 Выключить" if enabled else "🟢 Включить"
    rows = []
    for i, ch in enumerate(channels):
        rows.append([InlineKeyboardButton(f"❌ {ch['title']}", callback_data=f"ch_del_{i}")])
    rows.append([InlineKeyboardButton(toggle_label, callback_data="ch_toggle"),
                 InlineKeyboardButton("➕ Добавить канал", callback_data="ch_add")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
    status = "🟢 Включена" if enabled else "🔴 Выключена"
    text = f"📢 Проверка подписки: {status}\n\nКаналы:\n"
    for ch in channels:
        text += f"• {ch['title']} ({ch['id']})\n"
    if not channels:
        text += "Каналов нет.\n"
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
    return ADMIN_CHANNEL_MGMT

async def admin_add_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Формат: <id>|<название>|<ссылка>"""
    parts = update.message.text.strip().split('|')
    if len(parts) < 3:
        await update.message.reply_text(
            "Неверный формат. Введите:\n<id или @username>|<название>|<ссылка>\n\nПример:\n@mychannel|Мой канал|https://t.me/mychannel"
        )
        return ADMIN_ADD_CHANNEL
    ch_id   = parts[0].strip()
    title   = parts[1].strip()
    link    = parts[2].strip()
    db['admin_settings']['subscription_check']['channels'].append({'id': ch_id, 'title': title, 'invite_link': link})
    save_database()
    await update.message.reply_text(f"✅ Канал «{title}» добавлен!")
    return ADMIN_MAIN

# ─── СУБ-АДМИН ПАНЕЛЬ ────────────────────────────────────────────────────────
async def subadmin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_sub_admin(uid):
        await update.message.reply_text("Нет доступа.")
        return ConversationHandler.END
    await update.message.reply_text("🛡 Панель суб-администратора:", reply_markup=get_subadmin_keyboard())
    return SUBADMIN_MAIN

async def subadmin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid  = query.from_user.id
    data = query.data

    if data in ("sa_back", "sa_exit"):
        if data == "sa_exit":
            await query.edit_message_text("Выход из панели.")
            return ConversationHandler.END
        await query.edit_message_text("🛡 Панель суб-администратора:", reply_markup=get_subadmin_keyboard())
        return SUBADMIN_MAIN

    elif data == "sa_add_task":
        await query.edit_message_text("Выберите платформу:", reply_markup=get_sa_platform_keyboard(uid))
        return SUBADMIN_ADD_TASK_PLATFORM

    elif data == "sa_my_tasks":
        my = [(tid, t) for tid, t in db['tasks'].items() if t.get('created_by') == uid]
        if not my:
            await query.edit_message_text("У вас нет заданий.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")]]))
            return SUBADMIN_MAIN
        rows = []
        for tid, t in my:
            enabled = t.get('enabled', True)
            st = f"{t.get('slots_taken',0)}/{t.get('slots',0) or '∞'}"
            s = "🟢" if enabled else "🔴"
            rows.append([InlineKeyboardButton(f"{s} ID:{tid} | {t['platform']} | {t['price']}₽ | {st}", callback_data=f"sa_edit_{tid}")])
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")])
        await query.edit_message_text("📋 Ваши задания:", reply_markup=InlineKeyboardMarkup(rows))
        return SUBADMIN_TASK_MANAGEMENT

    elif data == "sa_queue":
        my_ids = {tid for tid, t in db['tasks'].items() if t.get('created_by') == uid}
        my_queue = [(i, it) for i, it in enumerate(db['admin_queue']) if it.get('task_data', {}).get('task_id') in my_ids]
        if not my_queue:
            await query.edit_message_text("Очередь пуста.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")]]))
            return SUBADMIN_QUEUE
        await query.edit_message_text(f"⏳ Очередь: {len(my_queue)} шт.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")]]))
        for i, it in my_queue:
            await send_review_notification(context.bot, it, i)
        return SUBADMIN_QUEUE

    elif data == "sa_final_queue":
        my_ids = {tid for tid, t in db['tasks'].items() if t.get('created_by') == uid}
        finals = [(i, it) for i, it in enumerate(db['admin_queue'])
                  if it.get('type') == 'FINAL_APPROVAL' and it.get('task_data', {}).get('task_id') in my_ids]
        if not finals:
            await query.edit_message_text("📭 Нет финальных проверок.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")]]))
            return SUBADMIN_QUEUE
        await query.edit_message_text(f"✅ Финальные проверки: {len(finals)} шт.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="sa_back")]]))
        for i, it in finals:
            await send_review_notification(context.bot, it, i)
        return SUBADMIN_QUEUE

    elif data == "sa_approved_reviews":
        return await show_approved_reviews(query, context, is_subadmin=True)

    # Редактирование задания
    elif data.startswith("sa_edit_"):
        task_id = int(data[len("sa_edit_"):])
        t = db['tasks'].get(task_id)
        if not t or t.get('created_by') != uid:
            await query.answer("Нет доступа!", show_alert=True)
            return SUBADMIN_TASK_MANAGEMENT
        return await show_task_edit_menu(query, context, task_id, sa=True)

    elif data.startswith("sa_edit_toggle_"):
        task_id = int(data[len("sa_edit_toggle_"):])
        t = db['tasks'].get(task_id)
        if t and t.get('created_by') == uid:
            t['enabled'] = not t.get('enabled', True)
            save_database()
        await query.edit_message_reply_markup(reply_markup=get_task_edit_keyboard(task_id, sa=True))
        return SUBADMIN_TASK_MANAGEMENT

    elif data.startswith("sa_edit_price_"):
        task_id = int(data[len("sa_edit_price_"):])
        _check_sa_owns(uid, task_id, query)
        context.user_data['sa_editing_task_id'] = task_id
        context.user_data['sa_editing_field'] = 'price'
        await query.edit_message_text(f"💰 Новая оплата для ID:{task_id}:")
        return SUBADMIN_EDIT_TASK_FIELD

    elif data.startswith("sa_edit_instruction_"):
        task_id = int(data[len("sa_edit_instruction_"):])
        _check_sa_owns(uid, task_id, query)
        context.user_data['sa_editing_task_id'] = task_id
        context.user_data['sa_editing_field'] = 'instruction'
        await query.edit_message_text(f"📝 Новая инструкция для ID:{task_id}:")
        return SUBADMIN_EDIT_TASK_FIELD

    elif data.startswith("sa_edit_photo_"):
        task_id = int(data[len("sa_edit_photo_"):])
        t = db['tasks'].get(task_id)
        if not t or t.get('created_by') != uid:
            await query.answer("Нет доступа!", show_alert=True)
            return SUBADMIN_TASK_MANAGEMENT
        _pending_photo_edit[uid] = task_id
        await query.edit_message_text(f"🖼 Отправьте фото инструкции для ID:{task_id}:")
        return SUBADMIN_TASK_MANAGEMENT

    elif data.startswith("sa_edit_link_"):
        task_id = int(data[len("sa_edit_link_"):])
        _check_sa_owns(uid, task_id, query)
        context.user_data['sa_editing_task_id'] = task_id
        context.user_data['sa_editing_field'] = 'link'
        await query.edit_message_text(f"🔗 Новая ссылка для ID:{task_id}:")
        return SUBADMIN_EDIT_TASK_FIELD

    elif data.startswith("sa_edit_slots_"):
        task_id = int(data[len("sa_edit_slots_"):])
        _check_sa_owns(uid, task_id, query)
        context.user_data['sa_editing_task_id'] = task_id
        context.user_data['sa_editing_field'] = 'slots'
        await query.edit_message_text(f"🎰 Новые слоты для ID:{task_id} (0 = ∞):")
        return SUBADMIN_EDIT_TASK_FIELD

    elif data.startswith("sa_edit_texts_"):
        task_id = int(data[len("sa_edit_texts_"):])
        t = db['tasks'].get(task_id)
        if not t or t.get('created_by') != uid:
            await query.answer("Нет доступа!", show_alert=True)
            return SUBADMIN_TASK_MANAGEMENT
        return await show_task_texts_menu(query, context, task_id, sa=True)

    elif data.startswith("sa_del_text_"):
        parts = data[len("sa_del_text_"):].split("_")
        task_id, text_idx = int(parts[0]), int(parts[1])
        t = db['tasks'].get(task_id)
        if t and t.get('created_by') == uid:
            texts = t.get('texts', [])
            if 0 <= text_idx < len(texts):
                texts.pop(text_idx)
                save_database()
        return await show_task_texts_menu(query, context, task_id, sa=True)

    elif data.startswith("sa_add_text_"):
        task_id = int(data[len("sa_add_text_"):])
        context.user_data['sa_editing_task_id'] = task_id
        context.user_data['sa_editing_field'] = 'add_text'
        await query.edit_message_text(f"📄 Новый текст для ID:{task_id}:")
        return SUBADMIN_EDIT_TASK_FIELD

    elif data.startswith("sa_del_task_"):
        task_id = int(data[len("sa_del_task_"):])
        t = db['tasks'].get(task_id)
        if not t or t.get('created_by') != uid:
            await query.answer("Нет доступа!", show_alert=True)
            return SUBADMIN_TASK_MANAGEMENT
        await query.edit_message_text(
            f"❗ Удалить задание ID:{task_id}?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Да", callback_data=f"sa_confirm_del_{task_id}"),
                 InlineKeyboardButton("⬅️ Нет", callback_data=f"sa_edit_{task_id}")]
            ])
        )
        return SUBADMIN_TASK_MANAGEMENT

    elif data.startswith("sa_confirm_del_"):
        task_id = int(data[len("sa_confirm_del_"):])
        t = db['tasks'].pop(task_id, None)
        if t:
            p = t['platform']
            if task_id in db['platform_tasks'].get(p, []):
                db['platform_tasks'][p].remove(task_id)
            save_database()
        await query.edit_message_text("✅ Задание удалено.", reply_markup=get_subadmin_keyboard())
        return SUBADMIN_MAIN

    return SUBADMIN_MAIN

def _check_sa_owns(uid, task_id, query=None):
    t = db['tasks'].get(task_id)
    if not t or t.get('created_by') != uid:
        return False
    return True

async def handle_sa_edit_task_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid     = update.effective_user.id
    task_id = context.user_data.get('sa_editing_task_id')
    field   = context.user_data.get('sa_editing_field')
    task = db['tasks'].get(task_id)
    if not task or task.get('created_by') != uid:
        await update.message.reply_text("Ошибка.", reply_markup=get_subadmin_keyboard())
        return SUBADMIN_MAIN
    value = update.message.text.strip()
    if field == 'price':
        try: task['price'] = float(value.replace(',', '.')); msg = f"✅ Оплата: {task['price']}₽"
        except: await update.message.reply_text("Введите число:"); return SUBADMIN_EDIT_TASK_FIELD
    elif field == 'instruction':
        task['instruction'] = value; msg = "✅ Инструкция обновлена."
    elif field == 'link':
        task['link'] = value; msg = "✅ Ссылка обновлена."
    elif field == 'slots':
        try: task['slots'] = int(value); msg = f"✅ Слоты: {task['slots'] or '∞'}"
        except: await update.message.reply_text("Введите число:"); return SUBADMIN_EDIT_TASK_FIELD
    elif field == 'add_text':
        task.setdefault('texts', []).append(value); msg = f"✅ Текст добавлен ({len(task['texts'])} шт.)"
    else:
        msg = "Готово."
    context.user_data.pop('sa_editing_task_id', None)
    context.user_data.pop('sa_editing_field', None)
    save_database()
    await update.message.reply_text(msg, reply_markup=get_task_edit_keyboard(task_id, sa=True))
    return SUBADMIN_TASK_MANAGEMENT

# ─── ДОБАВЛЕНИЕ ЗАДАНИЯ (СУБ-АДМИН) ─────────────────────────────────────────
async def subadmin_select_platform(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    if query.data == "sa_back":
        await query.edit_message_text("🛡 Панель:", reply_markup=get_subadmin_keyboard())
        return SUBADMIN_MAIN
    platform = query.data[len("admin_platform_"):]
    if not subadmin_can_platform(uid, platform):
        await query.answer("Эта площадка вам недоступна!", show_alert=True)
        return SUBADMIN_ADD_TASK_PLATFORM
    context.user_data['sa_platform'] = platform
    await query.edit_message_text(f"🔗 Введите ссылку для «{platform}»:")
    return SUBADMIN_ADD_TASK_LINK

async def subadmin_add_task_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['sa_link'] = update.message.text.strip()
    await update.message.reply_text("💰 Введите оплату (₽):")
    return SUBADMIN_ADD_TASK_PRICE

async def subadmin_add_task_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = float(update.message.text.replace(',', '.'))
        assert price > 0
    except Exception:
        await update.message.reply_text("Введите корректную сумму:")
        return SUBADMIN_ADD_TASK_PRICE
    context.user_data['sa_price'] = price
    await update.message.reply_text("📝 Введите инструкцию:")
    return SUBADMIN_ADD_TASK_INSTRUCTION

async def subadmin_add_task_instruction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['sa_instruction'] = update.message.text
    await update.message.reply_text("📅 Дневной лимит (0 = без лимита):")
    return SUBADMIN_ADD_TASK_DAILY_LIMIT

async def subadmin_add_task_daily_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        lim = int(update.message.text); assert lim >= 0
    except Exception:
        await update.message.reply_text("Введите число:")
        return SUBADMIN_ADD_TASK_DAILY_LIMIT
    context.user_data['sa_daily_limit'] = lim
    await update.message.reply_text("🎰 Количество слотов (0 = ∞):")
    return SUBADMIN_ADD_TASK_SLOTS

async def subadmin_add_task_slots(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        slots = int(update.message.text); assert slots >= 0
    except Exception:
        await update.message.reply_text("Введите число:")
        return SUBADMIN_ADD_TASK_SLOTS
    context.user_data['sa_slots'] = slots
    await update.message.reply_text(f"📄 Сколько текстов? (0-{MAX_TEXTS})")
    return SUBADMIN_ADD_TEXTS_COUNT

async def subadmin_add_texts_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        n = int(update.message.text); assert 0 <= n <= MAX_TEXTS
    except Exception:
        await update.message.reply_text(f"Введите 0-{MAX_TEXTS}:")
        return SUBADMIN_ADD_TEXTS_COUNT
    context.user_data['sa_texts_count'] = n
    context.user_data['sa_texts_list'] = []
    context.user_data['sa_text_index'] = 0
    if n == 0:
        return await finalize_task_creation(update, context)
    await update.message.reply_text("Введите текст №1:", reply_markup=get_texts_keyboard(0, n))
    return SUBADMIN_ADD_TEXT_CONTENT

async def subadmin_add_text_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.setdefault('sa_texts_list', []).append(update.message.text)
    idx = context.user_data.get('sa_text_index', 0) + 1
    context.user_data['sa_text_index'] = idx
    total = context.user_data.get('sa_texts_count', 0)
    if idx >= total:
        return await finalize_task_creation(update, context)
    await update.message.reply_text(f"Введите текст №{idx+1}:", reply_markup=get_texts_keyboard(idx, total))
    return SUBADMIN_ADD_TEXT_CONTENT

# ─── BACK TO PLATFORMS CALLBACK ──────────────────────────────────────────────
async def back_to_platforms_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("📱 Выберите платформу:", reply_markup=get_platform_keyboard(query.from_user.id))
    return TASK_PLATFORM

# ─── MAIN ─────────────────────────────────────────────────────────────────────
def main():
    TOKEN = "8219309738:AAG4xnf-qaR7VxYdI17E75uH8aSE3FLb0qo"

    load_database()

    # Автосохранение каждые 5 минут
    def auto_save():
        while True:
            time.sleep(300)
            save_database()
    threading.Thread(target=auto_save, daemon=True).start()
    atexit.register(save_database)

    application = Application.builder().token(TOKEN).build()

    # ── ConversationHandler: вывод средств ──
    withdraw_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(withdraw_start, pattern='^withdraw_start$')],
        states={
            WITHDRAWAL_AMOUNT:  [MessageHandler(filters.TEXT & ~filters.COMMAND, withdraw_amount)],
            WITHDRAWAL_BANK:    [MessageHandler(filters.TEXT & ~filters.COMMAND, withdraw_bank)],
            WITHDRAWAL_DETAILS: [MessageHandler(filters.TEXT & ~filters.COMMAND, withdraw_details)],
        },
        fallbacks=[CommandHandler('cancel', withdraw_cancel)],
        per_message=False,
        allow_reentry=True,
    )

    # ── ConversationHandler: задания ──
    task_conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Regex('^Выполнить задание$'), take_task_start),
            CallbackQueryHandler(take_task_callback, pattern='^take_task$'),
        ],
        states={
            TASK_PLATFORM: [
                CallbackQueryHandler(select_platform, pattern='^platform_'),
                CallbackQueryHandler(back_to_platforms_callback, pattern='^back_to_platforms$'),
            ],
            TASK_STEP_1_SCREEN: [MessageHandler(filters.PHOTO, handle_task_screen)],
        },
        fallbacks=[CommandHandler('cancel', task_cancel)],
        per_message=False,
        allow_reentry=True,
    )

    # ── ConversationHandler: admin panel ──
    admin_conv = ConversationHandler(
        entry_points=[CommandHandler('admin', admin_panel)],
        states={
            ADMIN_MAIN: [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_ADD_TASK_PLATFORM: [CallbackQueryHandler(admin_select_platform, pattern='^admin_platform_|admin_back')],
            ADMIN_ADD_TASK_LINK:         [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_task_link)],
            ADMIN_ADD_TASK_PRICE:        [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_task_price)],
            ADMIN_ADD_TASK_INSTRUCTION:  [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_task_instruction)],
            ADMIN_ADD_TASK_DAILY_LIMIT:  [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_task_daily_limit)],
            ADMIN_ADD_TASK_SLOTS:        [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_task_slots)],
            ADMIN_ADD_TEXTS_COUNT:       [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_texts_count)],
            ADMIN_ADD_TEXT_CONTENT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_text_content),
                CallbackQueryHandler(admin_panel_callback, pattern='^skip_text|finish_texts|cancel_task_creation'),
            ],
            ADMIN_TASK_MANAGEMENT:   [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_TASK_STATS:        [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_PLATFORM_STATS:    [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_MANAGE_SUBADMINS:  [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_ADD_SUBADMIN_USERNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_subadmin_username)],
            ADMIN_SUBADMIN_CUSTOM_DAYS:  [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_subadmin_custom_days)],
            ADMIN_CHANNEL_MGMT:      [CallbackQueryHandler(admin_panel_callback, pattern='.*')],
            ADMIN_ADD_CHANNEL:       [MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_channel)],
            EDIT_TASK_FIELD:         [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_task_field)],
        },
        fallbacks=[CommandHandler('cancel', task_cancel)],
        per_message=False,
        allow_reentry=True,
    )

    # ── ConversationHandler: subadmin panel ──
    subadmin_conv = ConversationHandler(
        entry_points=[CommandHandler('adminpanel', subadmin_panel)],
        states={
            SUBADMIN_MAIN:              [CallbackQueryHandler(subadmin_callback, pattern='^sa_|^approved_platform_')],
            SUBADMIN_ADD_TASK_PLATFORM: [CallbackQueryHandler(subadmin_select_platform, pattern='^admin_platform_|sa_back')],
            SUBADMIN_ADD_TASK_LINK:         [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_task_link)],
            SUBADMIN_ADD_TASK_PRICE:        [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_task_price)],
            SUBADMIN_ADD_TASK_INSTRUCTION:  [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_task_instruction)],
            SUBADMIN_ADD_TASK_DAILY_LIMIT:  [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_task_daily_limit)],
            SUBADMIN_ADD_TASK_SLOTS:        [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_task_slots)],
            SUBADMIN_ADD_TEXTS_COUNT:       [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_texts_count)],
            SUBADMIN_ADD_TEXT_CONTENT:      [MessageHandler(filters.TEXT & ~filters.COMMAND, subadmin_add_text_content)],
            SUBADMIN_TASK_MANAGEMENT:   [CallbackQueryHandler(subadmin_callback, pattern='^sa_|^approved_platform_')],
            SUBADMIN_QUEUE:             [CallbackQueryHandler(subadmin_callback, pattern='^sa_|^approved_platform_')],
            SUBADMIN_EDIT_TASK_FIELD:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_sa_edit_task_field)],
        },
        fallbacks=[CommandHandler('cancel', task_cancel)],
        per_message=False,
        allow_reentry=True,
    )

    # ── Регистрация ──
    application.add_handler(CommandHandler("start",   start))
    application.add_handler(CommandHandler("profile", profile))
    application.add_handler(CommandHandler("help",    help_command))
    application.add_handler(CommandHandler("balance", balance_command))
    application.add_handler(CommandHandler("menu",    main_menu))
    application.add_handler(CommandHandler("cancel",  task_cancel))

    application.add_handler(admin_conv)
    application.add_handler(subadmin_conv)
    application.add_handler(withdraw_conv)
    application.add_handler(task_conv)

    # Глобальный обработчик кнопки вывода (работает вне ConversationHandler)
    application.add_handler(CallbackQueryHandler(withdraw_start, pattern='^withdraw_start$'))

    application.add_handler(CallbackQueryHandler(handle_review_callback, pattern='^rev_(approve|reject|platform_fail|ban)_'))
    application.add_handler(CallbackQueryHandler(check_sub_callback, pattern='^check_sub$'))

    # Фото: инструкции задания или скриншоты отзывов
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo_messages))
    # Текст
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
        logger.error(f"Ошибка: {context.error}", exc_info=context.error)
        if update and isinstance(update, Update) and update.effective_message:
            try:
                await update.effective_message.reply_text("⚠️ Временная ошибка. Попробуйте позже.")
            except Exception:
                pass

    application.add_error_handler(error_handler)

    logger.info("Бот запущен!")
    print("=" * 50)
    print(f"БОТ ЗАПУЩЕН | Пользователей: {len(db['users'])} | Заданий: {len(db['tasks'])}")
    print("=" * 50)

    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == '__main__':
    main()
