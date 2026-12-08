# -*- coding: utf-8 -*-
"""
Бот ВК для склада: заявки на списание (с фото), расходники, вопросы,
срочность заявок, запросы информации от админа с ответом и фото,
комментарий администратора, кнопки отмены,
утренние и вечерние сообщения по графику, вечерняя оценка склада,
города (выбор при знакомстве, смена только админом), список пользователей,
массовая рассылка с перезаливом фото от имени сообщества (с запасной
пересылкой), проблемы с поступлением товара, обратная связь,
блокировка сотрудников, карточки обращений в админ-панели,
фото в карточках через пересылку, напоминания о неотвеченных запросах,
утренние фото склада и обязательная проверка погрузчиков с контролем
сдачи, слоты по городам, заявки на обслуживание техники,
пересылка фото-отчётов админам с подписью слота.
Версия: 3.18.3
"""

import os
import re
import sys
import json
import time
import sqlite3
import threading
import requests
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# ---------- Конфигурация ----------
load_dotenv()

VK_TOKEN = os.getenv("VK_TOKEN") or os.getenv("BOT_TOKEN", "")
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0") or 0)
ADMIN_IDS = [int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))]

DATA_DIR = os.getenv("DATA_DIR", "/app/data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = "."
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "warehouse.db"))

# За сколько минут до конца смены отправлять вечернее сообщение
END_OFFSET_MIN = 15

CITIES = ["Ярославль", "Рыбинск"]

# ---------- Фото-задачи ----------
# Утренние фото склада по городам: Рыбинск — 4 бокса, Ярославль — 1 бокс
MORNING_SLOTS = {
    "Рыбинск": [
        ("territory_1", "Общая территория №1"),
        ("territory_2", "Общая территория №2"),
        ("box_1", "Бокс №1"),
        ("box_2", "Бокс №2"),
        ("box_3", "Бокс №3"),
        ("box_4", "Бокс №4"),
    ],
    "Ярославль": [
        ("territory_1", "Общая территория №1"),
        ("territory_2", "Общая территория №2"),
        ("box_1", "Бокс №1"),
    ],
}

def morning_slots_for(city):
    return MORNING_SLOTS.get(city) or MORNING_SLOTS["Рыбинск"]

# Погрузчики по городам: Рыбинск — 2 шт., Ярославль — 1 шт.
FORKLIFT_SLOTS = {
    "Рыбинск": [
        ("fork1", "Погрузчик №1 — общий вид"),
        ("fork2", "Погрузчик №2 — общий вид"),
        ("tire1_1", "Погрузчик №1 — колесо 1"),
        ("tire1_2", "Погрузчик №1 — колесо 2"),
        ("tire1_3", "Погрузчик №1 — колесо 3"),
        ("tire1_4", "Погрузчик №1 — колесо 4"),
        ("tire2_1", "Погрузчик №2 — колесо 1"),
        ("tire2_2", "Погрузчик №2 — колесо 2"),
        ("tire2_3", "Погрузчик №2 — колесо 3"),
        ("tire2_4", "Погрузчик №2 — колесо 4"),
    ],
    "Ярославль": [
        ("fork1", "Погрузчик №1 — общий вид"),
        ("tire1_1", "Погрузчик №1 — колесо 1"),
        ("tire1_2", "Погрузчик №1 — колесо 2"),
        ("tire1_3", "Погрузчик №1 — колесо 3"),
        ("tire1_4", "Погрузчик №1 — колесо 4"),
    ],
}

def forklift_slots_for(city):
    return FORKLIFT_SLOTS.get(city) or FORKLIFT_SLOTS["Рыбинск"]

# Часы напоминаний (МСК) и вечерней сводки админам
REMIND_TIMES = [(10, 0), (14, 0)]
REPORT_TIME = (17, 0)

# Погрузчики: раз в N дней, начиная с даты ниже. Меняете дату — сдвигается весь график.
FORKLIFT_PERIOD_DAYS = 10
FORKLIFT_FIRST_DATE = "2026-12-05"

# ---------- База данных ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""
    CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        type TEXT,
        item TEXT,
        qty INTEGER,
        reason TEXT,
        status TEXT DEFAULT 'на согласовании'
    )
""")
db.commit()

def _add_column(table, column, decl):
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        db.commit()

_add_column("requests", "photo", "TEXT")
_add_column("requests", "urgency", "TEXT DEFAULT 'обычная'")
_add_column("requests", "creator", "INTEGER")
_add_column("requests", "admin_comment", "TEXT")
_add_column("requests", "msg_id", "INTEGER")

# Состояние диалогов — в базе, чтобы переживать перезапуски контейнера
db.execute("CREATE TABLE IF NOT EXISTS bot_state (user_id INTEGER PRIMARY KEY, data TEXT)")
db.commit()

# Сотрудники, которые писали боту (для рассылок и управления доступом)
db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)")
db.commit()
_add_column("users", "city", "TEXT")
_add_column("users", "blocked", "INTEGER DEFAULT 0")

# Оценки склада (value=0 — «не работал в эту смену»)
db.execute("""CREATE TABLE IF NOT EXISTS ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    value INTEGER,
    day TEXT,
    ts TEXT
)""")
db.commit()

# Журнал рассылок (чтобы не отправлять дважды)
db.execute("CREATE TABLE IF NOT EXISTS sched_log (day TEXT, kind TEXT, PRIMARY KEY (day, kind))")
db.commit()

# Фото-задачи: сдачи и отказы
db.execute("""CREATE TABLE IF NOT EXISTS photo_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT, kind TEXT, user_id INTEGER, slot TEXT,
    msg_id INTEGER, ts TEXT,
    UNIQUE (day, kind, user_id, slot)
)""")
db.commit()
db.execute("""CREATE TABLE IF NOT EXISTS photo_declines (
    day TEXT, kind TEXT, user_id INTEGER,
    PRIMARY KEY (day, kind, user_id)
)""")
db.commit()

db_lock = threading.Lock()

def get_state(user_id):
    with db_lock:
        row = db.execute("SELECT data FROM bot_state WHERE user_id=?", (user_id,)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            return None
    return None

def set_state(user_id, st):
    payload = json.dumps(st, ensure_ascii=False)
    with db_lock:
        try:
            db.execute(
                "INSERT INTO bot_state (user_id, data) VALUES (?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
                (user_id, payload),
            )
            db.commit()
        except Exception as e:
            print(f"  set_state: ON CONFLICT не сработал ({e}), пробую REPLACE")
            try:
                db.execute("REPLACE INTO bot_state (user_id, data) VALUES (?,?)",
                           (user_id, payload))
                db.commit()
            except Exception as e2:
                print(f"  set_state ОШИБКА: {e2}")

def pop_state(user_id):
    with db_lock:
        try:
            db.execute("DELETE FROM bot_state WHERE user_id=?", (user_id,))
            db.commit()
        except Exception as e:
            print(f"  pop_state ОШИБКА: {e}")

def register_user(user_id):
    """Возвращает True, если пользователь новый."""
    with db_lock:
        cur = db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        db.commit()
        return cur.rowcount > 0

def get_city(user_id):
    with db_lock:
        row = db.execute("SELECT city FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row and row[0] else None

def set_city(user_id, city):
    with db_lock:
        db.execute("UPDATE users SET city=? WHERE user_id=?", (city, user_id))
        db.commit()

def is_blocked(user_id):
    with db_lock:
        row = db.execute("SELECT blocked FROM users WHERE user_id=?",
                         (user_id,)).fetchone()
    return bool(row and row[0])

def set_blocked(user_id, val):
    with db_lock:
        db.execute("UPDATE users SET blocked=? WHERE user_id=?",
                   (1 if val else 0, user_id))
        db.commit()

def all_users():
    """Активные (не заблокированные) пользователи."""
    with db_lock:
        return [r[0] for r in db.execute(
            "SELECT user_id FROM users WHERE blocked=0").fetchall()]

def users_by_city(city):
    with db_lock:
        if city == "все":
            return [r[0] for r in db.execute(
                "SELECT user_id FROM users WHERE blocked=0").fetchall()]
        return [r[0] for r in db.execute(
            "SELECT user_id FROM users WHERE city=? AND blocked=0",
            (city,)).fetchall()]

def user_list_with_cities():
    """Активные пользователи со своими городами (для списков)."""
    with db_lock:
        return db.execute(
            "SELECT user_id, city FROM users WHERE blocked=0 "
            "ORDER BY city, user_id").fetchall()

def user_list_full():
    """Все пользователи, включая заблокированных."""
    with db_lock:
        return db.execute(
            "SELECT user_id, city, blocked FROM users ORDER BY blocked, user_id").fetchall()

def was_sent(day, kind):
    with db_lock:
        return db.execute("SELECT 1 FROM sched_log WHERE day=? AND kind=?",
                          (day, kind)).fetchone() is not None

def mark_sent(day, kind):
    with db_lock:
        try:
            db.execute("INSERT OR IGNORE INTO sched_log (day, kind) VALUES (?,?)", (day, kind))
            db.commit()
        except Exception:
            pass

def save_photo_task(user_id, kind, slot, msg_id):
    day = msk_now().strftime("%Y-%m-%d")
    with db_lock:
        db.execute(
            "INSERT OR IGNORE INTO photo_tasks (day, kind, user_id, slot, msg_id, ts) "
            "VALUES (?,?,?,?,?,?)",
            (day, kind, user_id, slot, msg_id, msk_now().isoformat()),
        )
        db.commit()

def photo_done_count(day, kind, user_id):
    with db_lock:
        row = db.execute(
            "SELECT COUNT(*) FROM photo_tasks WHERE day=? AND kind=? AND user_id=?",
            (day, kind, user_id),
        ).fetchone()
    return row[0]

def save_photo_decline(day, kind, user_id):
    with db_lock:
        db.execute(
            "INSERT OR IGNORE INTO photo_declines (day, kind, user_id) VALUES (?,?,?)",
            (day, kind, user_id),
        )
        db.commit()

def photo_declined(day, kind, user_id):
    with db_lock:
        row = db.execute(
            "SELECT 1 FROM photo_declines WHERE day=? AND kind=? AND user_id=?",
            (day, kind, user_id),
        ).fetchone()
    return row is not None

def photo_missing(day, kind):
    """Активные сотрудники без полного набора фото и без отказа."""
    result = []
    for uid in all_users():
        if is_admin(uid):
            continue
        if photo_declined(day, kind, uid):
            continue
        if kind == "morning":
            total = len(morning_slots_for(get_city(uid)))
        else:
            total = len(forklift_slots_for(get_city(uid)))
        if photo_done_count(day, kind, uid) < total:
            result.append((uid, get_city(uid)))
    return result

def is_forklift_day(day):
    """День проверки погрузчиков; если срок выпал на воскресенье — перенос на следующий день."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
        base = datetime.strptime(FORKLIFT_FIRST_DATE, "%Y-%m-%d").date()
    except ValueError:
        return False
    delta = (d - base).days
    if delta < 0:
        return False
    if delta % FORKLIFT_PERIOD_DAYS == 0 and d.weekday() != 6:
        return True
    # перенос с воскресенья на понедельник
    prev = d - timedelta(days=1)
    pd_ = (prev - base).days
    return (pd_ >= 0 and pd_ % FORKLIFT_PERIOD_DAYS == 0 and prev.weekday() == 6)

# ---------- Время и график ----------
try:
    from zoneinfo import ZoneInfo
    MSK = ZoneInfo("Europe/Moscow")
except Exception:
    MSK = timezone(timedelta(hours=3))  # запасной вариант: UTC+3

# График: пн-пт 08:00-18:00, сб 09:00-15:00, вс — выходной
SCHEDULE = {
    0: (8, 0, 18, 0),  # пн
    1: (8, 0, 18, 0),  # вт
    2: (8, 0, 18, 0),  # ср
    3: (8, 0, 18, 0),  # чт
    4: (8, 0, 18, 0),  # пт
    5: (9, 0, 15, 0),  # сб
    # 6 — воскресенье, отсутствует = выходной
}

def msk_now():
    return datetime.now(MSK)

# ---------- VK ----------
print("Стартовая проверка:")
print("  ВЕРСИЯ КОДА: 3.18.3 — фото-отчёты пересылаются админам по слотам")
print("  VK_TOKEN задан:", "да" if VK_TOKEN else "НЕТ — проверьте переменные окружения!")
print("  VK_GROUP_ID:", GROUP_ID if GROUP_ID else "0 — НЕ задан!")
print("  ADMIN_IDS:", ADMIN_IDS or "пусто")
print("  База данных:", DB_PATH)

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

from vk_api.upload import VkUpload
upload = VkUpload(vk_session)

try:
    longpoll = VkBotLongPoll(vk_session, GROUP_ID)
except Exception as e:
    print("ОШИБКА подключения к ВК:", e)
    print("Проверьте: 1) токен действителен; 2) VK_GROUP_ID — число без 'club';")
    print("3) Long Poll API включён в сообществе.")
    raise


# ---------- Клавиатуры ----------
def _btn(label, payload, color="primary"):
    return {"action": {"type": "text", "label": label,
                       "payload": json.dumps(payload)}, "color": color}


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def main_menu():
    return {"one_time": False, "buttons": [
        [_btn("📦 Списание товара", {"cmd": "writeoff"}, "negative"),
         _btn("🧴 Расходники", {"cmd": "supply"}, "positive")],
        [_btn("📥 Проблема с поступлением", {"cmd": "intake"}, "primary"),
         _btn("💬 Задать вопрос", {"cmd": "question"}, "secondary")],
        [_btn("📋 Мои заявки", {"cmd": "my"}),
         _btn("🗣 Обратная связь", {"cmd": "feedback"}, "secondary")],
        [_btn("🔧 Обслуживание техники", {"cmd": "maintenance"}, "negative"),
         _btn("❓ Помощь", {"cmd": "help"}, "primary")],
        [_btn("⚙️ Админ-панель", {"cmd": "admin"}, "secondary")],
    ]}


def city_keyboard():
    return {"one_time": True, "buttons": [
        [_btn("🏙 Ярославль", {"cmd": "setcity", "val": "Ярославль"}, "primary"),
         _btn("🏭 Рыбинск", {"cmd": "setcity", "val": "Рыбинск"}, "primary")],
    ]}


def admin_city_keyboard(uid):
    return {"one_time": True, "buttons": [
        [_btn("🏙 Ярославль", {"cmd": "adminsetcity", "val": "Ярославль", "id": uid}, "primary"),
         _btn("🏭 Рыбинск", {"cmd": "adminsetcity", "val": "Рыбинск", "id": uid}, "primary")],
        [_btn("↩️ Отмена", {"cmd": "cancel"}, "negative")],
    ]}


def mass_city_keyboard():
    return {"one_time": True, "buttons": [
        [_btn("🏙 Ярославль", {"cmd": "masscity", "val": "Ярославль"}, "primary"),
         _btn("🏭 Рыбинск", {"cmd": "masscity", "val": "Рыбинск"}, "primary")],
        [_btn("🌍 Все города", {"cmd": "masscity", "val": "все"}, "secondary"),
         _btn("↩️ Отмена", {"cmd": "cancel"}, "negative")],
    ]}


def cancel_kb(extra_row=None):
    """Клавиатура шага: необязательный ряд действий + кнопка отмены."""
    buttons = []
    if extra_row:
        buttons.append(extra_row)
    buttons.append([_btn("↩️ Отмена", {"cmd": "cancel"}, "negative")])
    return {"one_time": True, "buttons": buttons}


def back_to_menu_row():
    """Финальный ряд с навигацией для клавиатур списков."""
    return [
        _btn("⚙️ Админ-панель", {"cmd": "admin"}, "secondary"),
        _btn("🏠 Главное меню", {"cmd": "menu", "who": "admin"}, "secondary"),
    ]


def urgency_keyboard(req_type=None):
    def pl(val):
        p = {"cmd": "urgency", "val": val}
        if req_type:
            p["t"] = req_type
        return p
    return {"one_time": True, "buttons": [
        [_btn("⚪ Обычная", pl("обычная"), "secondary"),
         _btn("🔶 Срочная", pl("срочная"), "primary"),
         _btn("🔴 Очень срочно", pl("очень срочно"), "negative")],
    ]}


def rating_keyboard():
    return {"one_time": True, "buttons": [
        [_btn(f"{n}", {"cmd": "rate", "val": n}, "negative") for n in range(1, 6)],
        [_btn(f"{n}", {"cmd": "rate", "val": n}, "positive") for n in range(6, 11)],
        [_btn("🙈 Не работал в эту смену", {"cmd": "skiprate"}, "secondary")],
    ]}


def photo_task_keyboard(kind, done=0):
    label = "📷 Продолжить сдачу" if done > 0 else "📷 Сдать фото"
    return {"one_time": True, "buttons": [
        [_btn(label, {"cmd": "startphotos", "kind": kind}, "positive")],
        [_btn("🙈 Не моя смена", {"cmd": "notmine", "kind": kind}, "secondary")],
    ]}


def maintenance_keyboard(user_id):
    city = get_city(user_id)
    row = [_btn("🚜 Погрузчик №1", {"cmd": "mainttech", "val": "Погрузчик №1"}, "primary")]
    if city == "Рыбинск":
        row.append(_btn("🚜 Погрузчик №2", {"cmd": "mainttech", "val": "Погрузчик №2"}, "primary"))
    return {"one_time": True, "buttons": [
        row,
        [_btn("📦 Другая техника", {"cmd": "mainttech", "val": "Другая техника"}, "secondary"),
         _btn("↩️ Отмена", {"cmd": "cancel"}, "negative")],
    ]}


def count_pending():
    with db_lock:
        row = db.execute(
            "SELECT COUNT(*) FROM requests WHERE status='на согласовании' "
            "AND type IN ('writeoff','supply')").fetchone()
    return row[0]


def count_questions():
    with db_lock:
        row = db.execute(
            "SELECT COUNT(*) FROM requests WHERE type='question' "
            "AND status='на согласовании'").fetchone()
    return row[0]


def count_intake():
    with db_lock:
        row = db.execute(
            "SELECT COUNT(*) FROM requests WHERE type='intake' "
            "AND status='на рассмотрении'").fetchone()
    return row[0]


def count_maintenance():
    with db_lock:
        row = db.execute(
            "SELECT COUNT(*) FROM requests WHERE type='maintenance' "
            "AND status='на рассмотрении'").fetchone()
    return row[0]


def admin_keyboard():
    buttons = [
        [
            _btn(f"📥 Заявки ({count_pending()})", {"cmd": "pending"}, "primary"),
            _btn(f"💬 Вопросы ({count_questions()})", {"cmd": "questions"}, "secondary"),
        ],
        [
            _btn(f"📥 Поступления ({count_intake()})", {"cmd": "intakelist"}, "secondary"),
            _btn(f"🔧 Обслуживание ({count_maintenance()})", {"cmd": "maintlist"}, "secondary"),
        ],
        [
            _btn("✉️ Запрос информации", {"cmd": "inforeq"}, "secondary"),
            _btn("📨 Мои запросы", {"cmd": "myinforeq"}, "secondary"),
        ],
        [
            _btn("👥 Пользователи", {"cmd": "userlist"}, "secondary"),
            _btn("🏙 Города", {"cmd": "cities"}, "secondary"),
        ],
        [
            _btn("📣 Рассылка", {"cmd": "massmail"}, "primary"),
            _btn("🚫 Сотрудники", {"cmd": "manageusers"}, "secondary"),
        ],
    ]
    return {"one_time": False, "buttons": buttons}


# ---------- Отправка ----------
def send(user_id, text, keyboard=None, attachment=None, forward=None):
    params = {
        "user_id": user_id,
        "message": text,
        "random_id": vk_api.utils.get_random_id(),
    }
    if keyboard is not None:
        params["keyboard"] = json.dumps(keyboard, ensure_ascii=False)
    if attachment:
        params["attachment"] = ",".join(attachment) if isinstance(attachment, (list, tuple)) else attachment
    if forward:
        params["forward_messages"] = ",".join(str(m) for m in forward) if isinstance(forward, (list, tuple)) else str(forward)
    vk.messages.send(**params)


def broadcast(text, city="все", keyboard=None, attachment=None, forward=None):
    """Рассылка всем активным пользователям города (или всем)."""
    targets = users_by_city(city)
    delivered = 0
    for uid in targets:
        try:
            send(uid, text, keyboard, attachment, forward)
            delivered += 1
        except Exception as e:
            print(f"  Рассылка: не доставлено vk.com/id{uid}: {e}")
        time.sleep(0.4)  # бережём лимиты ВК
    return delivered, len(targets)


def notify_admins(text, keyboard=None, attachment=None, forward=None):
    for admin_id in ADMIN_IDS:
        try:
            send(admin_id, text, keyboard, attachment, forward)
        except Exception as e:
            print(f"  Не удалось уведомить админа {admin_id}: {e}")


def extract_photos(obj):
    photos = []
    for att in obj.get("attachments") or []:
        if att.get("type") == "photo":
            p = att.get("photo", {})
            if p.get("owner_id") and p.get("id"):
                photos.append(f"photo{p['owner_id']}_{p['id']}")
    return photos


def extract_attachments(obj):
    """Все вложения: фото, документы, аудио и т.п."""
    atts = []
    for att in obj.get("attachments") or []:
        t = att.get("type")
        item = att.get(t) or {}
        if item.get("owner_id") and item.get("id"):
            atts.append(f"{t}{item['owner_id']}_{item['id']}")
    return atts


def reupload_photos(obj):
    """Скачивает фото из сообщения админа и перезаливает от имени сообщества.
    Возвращает список вложений для рассылки."""
    result = []
    photos_found = [a for a in (obj.get("attachments") or [])
                    if a.get("type") == "photo"]
    print(f"  Рассылка: фото в сообщении админа: {len(photos_found)}")
    for att in photos_found:
        p = att.get("photo") or {}
        sizes = [(s.get("width") or 0, s.get("height") or 0, s.get("url"))
                 for s in (p.get("sizes") or []) if s.get("url")]
        sizes.sort(reverse=True)
        if not sizes:
            print("  Перезалив: у фото нет ссылок для скачивания")
            continue
        tmp = f"broadcast_{p.get('owner_id')}_{p.get('id')}.jpg"
        try:
            saved_id = None
            for w, h, url in sizes:
                try:
                    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"},
                                     timeout=15)
                    r.raise_for_status()
                    with open(tmp, "wb") as f:
                        f.write(r.content)
                    saved = upload.photo_messages(tmp)
                    if saved:
                        saved_id = f"photo{saved[0]['owner_id']}_{saved[0]['id']}"
                        print(f"  Рассылка: фото перезалито как {saved_id}")
                    break
                except Exception as e:
                    print(f"  Перезалив не удался ({w}x{h}): {e}")
            if saved_id:
                result.append(saved_id)
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass
    return result


# ---------- Тексты ----------
START_DAY_TEXT = (
    "🌅 Доброе утро! Рабочий день начинается.\n\n"
    "Пара минут на настройку:\n"
    "• Загляните на склад — проверьте, в каком он состоянии;\n"
    "• Завершите дела, оставшиеся со вчерашнего дня.\n\n"
    "Хорошего и продуктивного дня! 💪"
)

END_DAY_TEXT = (
    "🌇 До конца рабочего дня остаётся около получаса.\n\n"
    "Небольшой ритуал перед уходом:\n"
    "• Приведите рабочее место в должное состояние;\n"
    "• Если за день появились какие-то проблемы — сообщите руководителю.\n\n"
    "И оцените, пожалуйста, состояние склада сегодня — кнопки ниже 👇"
)

WELCOME_TEXT = (
    "Привет! Я бот склада 📦\n\n"
    "Со мной можно:\n"
    "• оформить заявку на списание товара (с фото) или на расходники;\n"
    "• сообщить о проблеме с поступлением товара;\n"
    "• задать вопрос администратору и получить ответ здесь же;\n"
    "• поделиться идеей или сказать, что не нравится — обратная связь "
    "нужна, чтобы сделать работу лучше.\n\n"
    "А по рабочему графику я буду напоминать о важных вещах в начале и "
    "в конце дня.\n\n"
    "Осталось последнее — из какого вы города?"
)

ONBOARDING_AFTER_CITY = (
    "Рад знакомству! 🎉\n\n"
    "Коротко о главном — кнопки внизу экрана:\n"
    "📦 Списание товара — заявка на списание, с обязательным фото.\n"
    "🧴 Расходники — заявка на недостающие материалы.\n"
    "📥 Проблема с поступлением — расскажите, если принимаемый товар "
    "пришёл не так, как ожидалось.\n"
    "💬 Задать вопрос — напишете вопрос, администратор ответит вам здесь же.\n"
    "🗣 Обратная связь — ваши идеи и замечания. Это нужно для улучшения "
    "работы, каждое сообщение админы видят и читают.\n"
    "📋 Мои заявки — статусы всех ваших обращений.\n"
    "🔧 Обслуживание техники — если техника требует ремонта или ТО, "
    "оформите заявку: выберите технику, опишите проблему, приложите фото.\n\n"
    "На любом шаге есть кнопка «↩️ Отмена». Если что непонятно — «❓ Помощь».\n\n"
    "По утрам я буду просить фото склада, а раз в 10 дней — фото погрузчиков "
    "и давления в шинах. Это обязательные проверки."
)

def is_admin(user_id):
    return user_id in ADMIN_IDS

def status_label(s):
    return {"на согласовании": "🕒 на согласовании",
            "согласована": "✅ согласована",
            "отклонена": "❌ отклонена",
            "отвечен": "✅ отвечен",
            "на рассмотрении": "🔎 на рассмотрении",
            "обработана": "✅ обработана",
            "принято": "✅ принято"}.get(s, s)

def human_type(t):
    return {"writeoff": "Списание", "supply": "Расходники", "question": "Вопрос",
            "info_request": "Запрос информации",
            "intake": "Проблема с поступлением",
            "feedback": "Обратная связь",
            "maintenance": "Обслуживание техники"}.get(t, t)

def urgency_label(u):
    return {"обычная": "⚪ обычная", "срочная": "🔶 срочная",
            "очень срочно": "🔴 ОЧЕНЬ СРОЧНО"}.get(u, u or "обычная")

HELP_TEXT = (
    "📖 Немного о том, как я работаю:\n\n"
    "📦 Списание товара — оформите заявку на списание: срочность, товар, "
    "количество, причина и обязательное фото. Заявка уйдёт администратору.\n\n"
    "🧴 Расходники — заявка на недостающие материалы, фото не нужно.\n\n"
    "📥 Проблема с поступлением — если принимаемый товар пришёл с "
    "расхождениями, недостачей или повреждениями, опишите проблему "
    "(и приложите фото, если есть) — админы узнают сразу.\n\n"
    "🔧 Обслуживание техники — если техника требует ремонта или ТО, "
    "оформите заявку: выберите технику, опишите проблему, приложите фото.\n\n"
    "💬 Задать вопрос — напишите вопрос, я передам его администратору, "
    "а ответ пришлю вам сюда.\n\n"
    "🗣 Обратная связь — ваши идеи, замечания и пожелания. Эта информация "
    "нужна для улучшения работы — всё читается и учитывается.\n\n"
    "📋 Мои заявки — здесь видно статус каждого обращения и комментарии "
    "администратора. Неотвеченные запросы информации можно открыть кнопкой ниже.\n\n"
    "📷 Фото-задачи — каждое утро я прошу фото склада (общие территории "
    "и боксы), а раз в 10 дней — фото погрузчиков и давления в шинах "
    "каждого колеса. Сдача по шагам, кнопкой «📷 Сдать фото». Если сегодня "
    "не ваша смена или вы не работник склада — кнопка «🙈 Не моя смена».\n\n"
    "🏙 Город выбирается при знакомстве. Если нужно сменить — обратитесь "
    "к администратору.\n\n"
    "↩️ На любом шаге есть кнопка «Отмена» — нажмите её, и я всё сброшу."
)


def save_request(user_id, req_type, item, qty, reason, photo=None,
                 urgency="обычная", creator=None, status=None, msg_id=None):
    with db_lock:
        if status:
            cur = db.execute(
                "INSERT INTO requests (user_id, type, item, qty, reason, photo, urgency, creator, status, msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (user_id, req_type, item, qty, reason, photo, urgency, creator, status, msg_id),
            )
        else:
            cur = db.execute(
                "INSERT INTO requests (user_id, type, item, qty, reason, photo, urgency, creator, msg_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, req_type, item, qty, reason, photo, urgency, creator, msg_id),
            )
        db.commit()
        return cur.lastrowid


def save_rating(user_id, value):
    now = msk_now()
    day = now.strftime("%Y-%m-%d")
    with db_lock:
        already = db.execute(
            "SELECT 1 FROM ratings WHERE user_id=? AND day=?", (user_id, day)
        ).fetchone()
        if already:
            return None
        db.execute(
            "INSERT INTO ratings (user_id, value, day, ts) VALUES (?,?,?,?)",
            (user_id, value, day, now.isoformat()),
        )
        db.commit()
        row = db.execute(
            "SELECT AVG(CASE WHEN value>0 THEN value END), "
            "SUM(CASE WHEN value>0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN value=0 THEN 1 ELSE 0 END) "
            "FROM ratings WHERE day=?", (day,)
        ).fetchone()
    return row  # (средняя, работавших, не работавших)


def parse_user_id(text):
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else 0


def show_user_list(admin_id, header="👥 Пользователи бота:"):
    rows = user_list_with_cities()
    if not rows:
        send(admin_id, "Пока пользователей нет — как только кто-то напишет боту, "
                       "он появится в списке.", admin_keyboard())
        return []
    lines = []
    numbered = []
    for i, (uid, city) in enumerate(rows, 1):
        city_s = city or "не указан"
        lines.append(f"{i}. vk.com/id{uid} · {city_s}")
        numbered.append(uid)
    send(admin_id, header + "\n\n" + "\n".join(lines) +
         "\n\nДля запроса информации введите номер из списка или ID.",
         admin_keyboard())
    return numbered


# ---------- Списки и карточки для админа ----------
def show_pending(admin_id):
    rows = db.execute(
        "SELECT id, type, item, qty, reason, user_id, photo, urgency FROM requests "
        "WHERE status='на согласовании' AND type IN ('writeoff','supply') ORDER BY id"
    ).fetchall()
    if not rows:
        send(admin_id, "🎉 Всё разобрано — заявок на согласование нет.", admin_keyboard())
        return
    lines = []
    for r in rows:
        mark = " 📷" if r[6] else ""
        lines.append(
            f"🗂 №{r[0]}{mark} · {urgency_label(r[7])} · {human_type(r[1])}\n"
            f"📦 {r[2]} × {r[3]}\n"
            f"👤 vk.com/id{r[5]}"
        )
    kb = {"one_time": False, "buttons": [
        [_btn(f"👁 №{r[0]}", {"cmd": "card", "id": r[0], "back": "pending"}, "secondary")
         for r in chunk]
        for chunk in chunks(rows, 3)
    ] + [back_to_menu_row()]}
    send(admin_id, "📥 Заявки, ждущие решения:\n\n" + "\n\n".join(lines) +
         "\n\nНажмите «👁 №N», чтобы открыть карточку и принять решение.",
         kb)


def show_intake_list(admin_id):
    rows = db.execute(
        "SELECT id, reason, user_id, photo, status FROM requests "
        "WHERE type='intake' ORDER BY id DESC LIMIT 10"
    ).fetchall()
    if not rows:
        send(admin_id, "Проблем с поступлением пока не сообщали.", admin_keyboard())
        return
    lines = []
    open_ids = []
    for r in rows:
        mark = " 📷" if r[3] else ""
        lines.append(f"🗂 №{r[0]}{mark} · {status_label(r[4])} · vk.com/id{r[2]}\n"
                     f"💬 {r[1][:120]}")
        if r[4] == "на рассмотрении":
            open_ids.append(r[0])
    kb = {"one_time": False, "buttons": [
        [_btn(f"👁 №{rid}", {"cmd": "card", "id": rid, "back": "intake"}, "secondary")
         for rid in chunk]
        for chunk in chunks(open_ids, 3) if chunk
    ] + [back_to_menu_row()]}
    text = "📥 Проблемы с поступлением товара:\n\n" + "\n\n".join(lines)
    if open_ids:
        text += "\n\nОткрытые — кнопками «👁 №N» ниже."
    else:
        text += "\n\nОткрытых проблем нет."
    send(admin_id, text, kb)


def show_maintenance_list(admin_id):
    rows = db.execute(
        "SELECT id, reason, user_id, photo, status, item FROM requests "
        "WHERE type='maintenance' ORDER BY id DESC LIMIT 10"
    ).fetchall()
    if not rows:
        send(admin_id, "Заявок на обслуживание техники пока не было.", admin_keyboard())
        return
    lines = []
    open_ids = []
    for r in rows:
        mark = " 📷" if r[3] else ""
        lines.append(f"🔧 №{r[0]}{mark} · {r[5]} · {status_label(r[4])} · vk.com/id{r[2]}\n"
                     f"💬 {r[1][:120]}")
        if r[4] == "на рассмотрении":
            open_ids.append(r[0])
    kb = {"one_time": False, "buttons": [
        [_btn(f"👁 №{rid}", {"cmd": "card", "id": rid, "back": "maint"}, "secondary")
         for rid in chunk]
        for chunk in chunks(open_ids, 3) if chunk
    ] + [back_to_menu_row()]}
    text = "🔧 Заявки на обслуживание техники:\n\n" + "\n\n".join(lines)
    if open_ids:
        text += "\n\nОткрытые — кнопками «👁 №N» ниже."
    else:
        text += "\n\nОткрытых заявок нет."
    send(admin_id, text, kb)


def show_questions_list(admin_id):
    rows = db.execute(
        "SELECT id, reason, user_id, urgency FROM requests "
        "WHERE type='question' AND status='на согласовании' ORDER BY id"
    ).fetchall()
    if not rows:
        send(admin_id, "🎉 Открытых вопросов нет — всё отвечено.", admin_keyboard())
        return
    lines = []
    for r in rows:
        lines.append(f"💬 №{r[0]} · {urgency_label(r[3])} · vk.com/id{r[2]}\n"
                     f"❓ {r[1][:150]}")
    kb = {"one_time": False, "buttons": [
        [_btn(f"✏️ №{r[0]}", {"cmd": "reply", "id": r[0]}, "primary") for r in chunk]
        for chunk in chunks(rows, 3)
    ] + [back_to_menu_row()]}
    send(admin_id, "💬 Открытые вопросы сотрудников:\n\n" + "\n\n".join(lines) +
         "\n\nКнопкой «✏️ №N» можно ответить в любой момент.",
         kb)


def show_feedback_list(admin_id):
    rows = db.execute(
        "SELECT id, reason, user_id, status FROM requests "
        "WHERE type='feedback' ORDER BY id DESC LIMIT 10"
    ).fetchall()
    if not rows:
        send(admin_id, "Обратной связи пока не было.", admin_keyboard())
        return
    lines = [f"🗣 №{r[0]} · {status_label(r[3])} · vk.com/id{r[2]}\n💬 {r[1][:150]}"
             for r in rows]
    ids = [r[0] for r in rows]
    kb = {"one_time": False, "buttons": [
        [_btn(f"👁 №{rid}", {"cmd": "card", "id": rid, "back": "fb"}, "secondary")
         for rid in chunk]
        for chunk in chunks(ids, 3)
    ] + [back_to_menu_row()]}
    send(admin_id, "🗣 Обратная связь от сотрудников:\n\n" + "\n\n".join(lines), kb)


def show_request_card(admin_id, req_id, backto="pending"):
    """Карточка обращения: все детали + кнопки решения."""
    try:
        req_id = int(req_id)
    except (TypeError, ValueError):
        send(admin_id, "Не понял номер обращения.", admin_keyboard())
        return
    row = db.execute(
        "SELECT id, user_id, type, item, qty, reason, photo, urgency, status, creator, msg_id "
        "FROM requests WHERE id=?", (req_id,)
    ).fetchone()
    if not row:
        send(admin_id, f"Обращение №{req_id} не нашлось — возможно, было удалено.",
             admin_keyboard())
        return
    req_id, req_user, rtype, item, qty, reason, photo, urgency, status, creator, orig_msg_id = row
    body = (
        f"🗂 Обращение №{req_id}\n"
        f"{human_type(rtype)} · {status_label(status)}\n"
        f"{urgency_label(urgency)}\n"
        f"👤 vk.com/id{req_user} ({get_city(req_user) or 'город не указан'})\n"
    )
    if item and item != "-":
        body += f"📦 {item} × {qty}\n"
    if reason:
        body += f"💬 {reason}\n"
    if photo:
        body += "📷 Фото — в пересланном сообщении ниже\n"
    if creator:
        body += f"✉️ Запрос создал vk.com/id{creator}\n"

    buttons = []
    if rtype in ("writeoff", "supply") and status == "на согласовании":
        buttons.append([
            _btn("✅ Согласовать", {"cmd": "approve", "id": req_id, "back": backto}, "positive"),
            _btn("❌ Отклонить", {"cmd": "reject", "id": req_id, "back": backto}, "negative"),
        ])
    if rtype == "intake" and status == "на рассмотрении":
        buttons.append([
            _btn("✅ Обработано", {"cmd": "intakedone", "id": req_id}, "positive"),
        ])
    if rtype == "maintenance" and status == "на рассмотрении":
        buttons.append([
            _btn("✅ Обработано", {"cmd": "maintdone", "id": req_id}, "positive"),
        ])
    back_label = {"pending": "к заявкам", "intake": "к поступлениям",
                  "fb": "к обратной связи", "questions": "к вопросам",
                  "maint": "к обслуживанию"}.get(backto, "к списку")
    buttons.append([_btn(f"↩️ {back_label}", {"cmd": "cardback", "val": backto}, "secondary")])
    kb = {"one_time": True, "buttons": buttons}
    if orig_msg_id:
        send(admin_id, body, kb, forward=[orig_msg_id])
    elif photo:
        send(admin_id, body + "\n(фото недоступно — заявка создана до обновления)", kb)
    else:
        send(admin_id, body, kb)


def show_my_info_requests(admin_id):
    rows = db.execute(
        "SELECT id, user_id, reason, status FROM requests "
        "WHERE type='info_request' AND creator=? ORDER BY id DESC LIMIT 10",
        (admin_id,),
    ).fetchall()
    if not rows:
        send(admin_id, "Пока тихо: вы ещё не отправляли запросов информации.", admin_keyboard())
        return
    lines = [f"№{r[0]} · {status_label(r[3])} · vk.com/id{r[1]} · {r[2][:100]}" for r in rows]
    send(admin_id, "📨 Ваши запросы информации:\n\n" + "\n".join(lines), admin_keyboard())


def handle_admin_command(admin_id, payload):
    cmd = payload.get("cmd")
    if cmd == "admin":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        send(admin_id, "⚙️ Админ-панель. Что делаем?", admin_keyboard())
    elif cmd == "pending":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_pending(admin_id)
    elif cmd == "intakelist":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_intake_list(admin_id)
    elif cmd == "maintlist":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_maintenance_list(admin_id)
    elif cmd == "questions":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_questions_list(admin_id)
    elif cmd == "fblist":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_feedback_list(admin_id)
    elif cmd == "card":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_request_card(admin_id, payload.get("id"), payload.get("back", "pending"))
    elif cmd == "cardback":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        backto = payload.get("val", "pending")
        if backto == "intake":
            show_intake_list(admin_id)
        elif backto == "maint":
            show_maintenance_list(admin_id)
        elif backto == "fb":
            show_feedback_list(admin_id)
        elif backto == "questions":
            show_questions_list(admin_id)
        else:
            show_pending(admin_id)
    elif cmd == "intakedone":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        req_id = payload.get("id")
        row = db.execute(
            "SELECT user_id FROM requests WHERE id=? AND type='intake'", (req_id,)
        ).fetchone()
        if not row:
            send(admin_id, f"Обращение №{req_id} не нашлось.", admin_keyboard())
            return
        with db_lock:
            db.execute("UPDATE requests SET status='обработана' WHERE id=?", (req_id,))
            db.commit()
        send(admin_id, f"Готово! Проблема с поступлением №{req_id} отмечена обработанной.",
             admin_keyboard())
        try:
            send(row[0], f"✅ Ваша проблема с поступлением товара №{req_id} обработана "
                         f"администратором. Спасибо за внимательность!")
        except Exception as e:
            print(f"  Не удалось уведомить сотрудника: {e}")
    elif cmd == "maintdone":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        req_id = payload.get("id")
        row = db.execute(
            "SELECT user_id, item FROM requests WHERE id=? AND type='maintenance'",
            (req_id,)).fetchone()
        if not row:
            send(admin_id, f"Заявка №{req_id} не нашлась.", admin_keyboard())
            return
        with db_lock:
            db.execute("UPDATE requests SET status='обработана' WHERE id=?", (req_id,))
            db.commit()
        send(admin_id, f"Готово! Обслуживание №{req_id} отмечено обработанным.", admin_keyboard())
        try:
            send(row[0], f"✅ Ваша заявка на обслуживание «{row[1]}» №{req_id} обработана.")
        except Exception as e:
            print(f"  Не удалось уведомить сотрудника: {e}")
    elif cmd == "userlist":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_user_list(admin_id)
    elif cmd == "cities":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        numbered = show_user_list(admin_id,
                                  header="🏙 Смена города сотруднику. Выберите номер из списка:")
        set_state(admin_id, {
            "type": "setcityadmin", "step": "target",
            "targets": {str(i + 1): uid for i, uid in enumerate(numbered)},
        })
    elif cmd == "manageusers":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        rows = user_list_full()
        if not rows:
            send(admin_id, "Пока пользователей нет.", admin_keyboard())
            return
        lines, numbered = [], []
        for i, (uid, city, blk) in enumerate(rows, 1):
            mark = " 🚫 заблокирован" if blk else ""
            lines.append(f"{i}. vk.com/id{uid} · {city or 'не указан'}{mark}")
            numbered.append(uid)
        set_state(admin_id, {
            "type": "manageusers", "step": "pick",
            "targets": {str(i + 1): uid for i, uid in enumerate(numbered)},
        })
        send(admin_id, "🚫 Управление доступом:\n\n" + "\n".join(lines) +
             "\n\nВыберите номер сотрудника (или введите ID).",
             cancel_kb())
    elif cmd == "inforeq":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        numbered = show_user_list(admin_id, header="✉️ Кому отправить запрос? Выберите из списка:")
        set_state(admin_id, {
            "type": "inforeq", "step": "target",
            "targets": {str(i + 1): uid for i, uid in enumerate(numbered)},
        })
    elif cmd == "massmail":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        set_state(admin_id, {"type": "massmail", "step": "city"})
        send(admin_id, "📣 Рассылка. Какому городу отправим?", mass_city_keyboard())
    elif cmd == "myinforeq":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        show_my_info_requests(admin_id)
    elif cmd == "reply":
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        req_id = payload.get("id")
        row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
        if not row:
            send(admin_id, f"Хм, вопрос №{req_id} не нашёлся.", admin_keyboard())
            return
        set_state(admin_id, {"type": "answer", "step": "text", "req_id": req_id})
        send(admin_id, f"✏️ Пишите ответ на вопрос №{req_id} — отправлю его автору.",
             cancel_kb())
    elif cmd in ("approve", "reject"):
        if not is_admin(admin_id):
            send(admin_id, "⚙️ Админ-панель доступна только администраторам.")
            return
        req_id = payload.get("id")
        row = db.execute(
            "SELECT user_id, type, item, qty FROM requests WHERE id=?", (req_id,)
        ).fetchone()
        if not row:
            send(admin_id, f"Заявка №{req_id} не нашлась — возможно, её уже обработали.",
                 admin_keyboard())
            return
        set_state(admin_id, {
            "type": "decision", "step": "comment",
            "req_id": req_id,
            "decision": "согласована" if cmd == "approve" else "отклонена",
            "req_user": row[0], "item": row[2], "qty": row[3],
            "back": payload.get("back", "pending"),
        })
        emoji = "✅" if cmd == "approve" else "❌"
        send(admin_id,
             f"{emoji} Заявка №{req_id} ({row[2]} × {row[3]}): "
             f"{'согласовываем' if cmd == 'approve' else 'отклоняем'}.\n\n"
             f"💬 Напишите комментарий для сотрудника — например: "
             f"«товар списан, утилизируйте».\n"
             f"Или выберите вариант кнопкой ниже.",
             cancel_kb([_btn("💬 Без комментария", {"cmd": "nocomment"}, "secondary")]))


def finish_decision(admin_id, st, comment_text):
    """Применяет решение админа и уведомляет сотрудника."""
    req_id = st.get("req_id")
    decision = st.get("decision")

    if not req_id or not decision:
        print(f"  finish_decision: потеряно состояние у админа {admin_id}: {st}")
        pop_state(admin_id)
        send(admin_id,
             "🙂 Похоже, я потерял контекст заявки — ничего не испортил, не волнуйтесь.\n"
             "Нажмите «📥 Заявки» и откройте карточку заново.",
             admin_keyboard())
        return

    with db_lock:
        db.execute("UPDATE requests SET status=?, admin_comment=? WHERE id=?",
                   (decision, comment_text or None, req_id))
        db.commit()
    send(admin_id, f"Готово! Заявка №{req_id} — {status_label(decision)}.",
         admin_keyboard())
    head = "✅ Хорошая новость" if decision == "согласована" else "❌ Решение по заявке"
    tail = f"\n\n💬 Комментарий администратора: {comment_text}" if comment_text else ""
    try:
        send(st.get("req_user"),
             f"{head}! Заявка №{req_id} — {status_label(decision)}.\n"
             f"📦 {st.get('item')} × {st.get('qty')}{tail}")
    except Exception as e:
        print(f"  Не удалось уведомить сотрудника: {e}")
    pop_state(admin_id)


def handle_rate(user_id, value):
    """Сохраняет вечернюю оценку склада (0 = не работал) и уведомляет админов."""
    result = save_rating(user_id, value)
    if result is None:
        send(user_id, "Сегодня вы уже отметились — спасибо! Один ответ за день 🙂",
             main_menu())
        return
    avg, worked, skipped = result
    avg_s = f"{avg:.1f}/10" if avg is not None else "пока нет оценок"
    if value == 0:
        send(user_id, "Понял, отдохните 🙂\nЕсли будете работать в следующую смену — "
                      "вечером пришлю оценку.", main_menu())
        notify_admins(
            f"📊 Оценка склада за {msk_now().strftime('%d.%m.%Y')}:\n"
            f"👤 vk.com/id{user_id} — 🙈 не работал в эту смену\n\n"
            f"Средняя за сегодня: {avg_s} (оценок: {worked}, не работали: {skipped})"
        )
    else:
        send(user_id, f"Спасибо! Оценка {value}/10 принята 🙏\n"
                      f"Хорошего вечера и до завтра!",
             main_menu())
        notify_admins(
            f"📊 Оценка склада за {msk_now().strftime('%d.%m.%Y')}:\n"
            f"👤 vk.com/id{user_id} — {value}/10\n\n"
            f"Средняя за сегодня: {avg_s} (оценок: {worked}, не работали: {skipped})"
        )


def ask_city(user_id):
    set_state(user_id, {"type": "setcity"})
    send(user_id, WELCOME_TEXT, city_keyboard())


def send_menu(user_id, prefix="Выберите действие 👇"):
    """Главное меню; для сотрудников — с кнопками неотвеченных запросов."""
    kb = main_menu()
    reminder = ""
    if not is_admin(user_id):
        open_reqs = db.execute(
            "SELECT id FROM requests WHERE user_id=? AND type='info_request' "
            "AND status!='отвечен' ORDER BY id DESC LIMIT 5", (user_id,)
        ).fetchall()
        if open_reqs:
            reminder = ("\n\n✉️ У вас есть запросы информации без ответа — "
                        "кнопки ниже откроют форму ответа.")
            for (rid,) in open_reqs:
                kb["buttons"].append(
                    [_btn(f"✍️ Ответить №{rid}",
                          {"cmd": "answerinfo", "id": rid}, "primary")])
    send(user_id, prefix + reminder, kb)


def photo_kind_label(kind):
    return "утренние фото склада" if kind == "morning" else "фото погрузчиков и шин"


def send_photo_task(user_id, kind, remind=False):
    day = msk_now().strftime("%Y-%m-%d")
    total = (len(morning_slots_for(get_city(user_id))) if kind == "morning"
             else len(forklift_slots_for(get_city(user_id))))
    done = photo_done_count(day, kind, user_id)
    if done >= total:
        return
    if kind == "morning":
        if remind:
            text = (f"⏰ Напоминание: фото склада ещё не сданы ({done} из {total}).\n"
                    f"Нажмите «📷 Сдать фото» — я проведу по шагам.")
        else:
            text = ("🌅 Доброе утро! Сегодня нужно прислать фото склада:\n"
                    f"• общие территории и боксы — всего {total} фото.\n\n"
                    "Нажмите «📷 Сдать фото» — я проведу по шагам.\n\n"
                    "Если сегодня не ваша смена или вы не работник склада — кнопка ниже 👇")
    else:
        if remind:
            text = (f"⏰ Напоминание: фото погрузчиков и давления в шинах не сданы "
                    f"({done} из {total}). Это обязательная проверка.\n"
                    f"Нажмите «📷 Сдать фото».")
        else:
            text = ("🚜 Сегодня обязательная проверка погрузчиков (раз в 10 дней):\n"
                    f"• общие фото и давление в шинах каждого колеса — всего {total} фото;\n\n"
                    "Нажмите «📷 Сдать фото» — я проведу по шагам.\n\n"
                    "Если сегодня не ваша смена или вы не работник склада — кнопка ниже 👇")
    send(user_id, text, photo_task_keyboard(kind, done=done))


def start_photo_flow(user_id, kind):
    slots = (morning_slots_for(get_city(user_id)) if kind == "morning"
             else forklift_slots_for(get_city(user_id)))
    set_state(user_id, {"type": f"photo_{kind}", "step": "slot", "idx": 0,
                        "slots": [s[0] for s in slots],
                        "labels": [s[1] for s in slots],
                        "kind": kind})
    send(user_id,
         f"📷 Начинаем: {photo_kind_label(kind)}.\n"
         f"Слот 1 из {len(slots)}: {slots[0][1]}.\n\n"
         f"Прикрепите фото к сообщению (скрепка 📎).",
         cancel_kb([_btn("🙈 Не моя смена", {"cmd": "notmine", "kind": kind}, "secondary")]))


def photo_report_text(day):
    lines = [f"📋 Контроль фото за {datetime.strptime(day, '%Y-%m-%d').strftime('%d.%m.%Y')}:"]

    def kind_line(kind, title):
        missing = photo_missing(day, kind)
        if not missing:
            return f"\n{title}: все сдали или отказались ✅"
        by_city = {}
        for uid, city in missing:
            by_city.setdefault(city or "город не указан", []).append(uid)
        block = f"\n{title} — НЕ СДАНО:"
        for city, uids in by_city.items():
            block += f"\n  {city}: " + ", ".join(f"vk.com/id{u}" for u in uids)
        return block

    lines.append(kind_line("morning", "🌅 Фото склада"))
    if is_forklift_day(day):
        lines.append(kind_line("forklift", "🚜 Погрузчики и шины"))
        return "\n".join(lines)
    if "НЕ СДАНО" in "\n".join(lines):
        return "\n".join(lines)
    return None  # всё чисто — сводку не шлём


def handle_message(user_id, text, payload, obj, msg_id):
    cmd = payload.get("cmd") if payload else None
    print(f"Входящее: user={user_id} cmd={cmd} text={text[:60]!r} msg_id={msg_id}")
    register_user(user_id)

    # --- Заблокированные не обслуживаются (кроме админов) ---
    if is_blocked(user_id) and not is_admin(user_id):
        print(f"  Игнорирую сообщение заблокированного user={user_id}")
        return

    # --- Новички (кроме админов) сначала знакомятся и выбирают город ---
    if not is_admin(user_id) and not get_city(user_id) and cmd != "setcity":
        if cmd:  # нажали кнопку из старого меню — сбрасываем и начинаем знакомство
            pop_state(user_id)
        ask_city(user_id)
        return

    # --- Выбор города при знакомстве (сменить позже может только админ) ---
    if cmd == "setcity":
        st = get_state(user_id)
        city = payload.get("val")
        if city in CITIES and st and st.get("type") == "setcity":
            set_city(user_id, city)
            pop_state(user_id)
            send(user_id, f"Отлично, ваш город — {city} 🏙", main_menu())
            send(user_id, ONBOARDING_AFTER_CITY, main_menu())
        elif city in CITIES:
            # Кнопка от старой клавиатуры без активного знакомства — самостоятельная смена закрыта
            send(user_id, "Сменить город самостоятельно нельзя — обратитесь к "
                          "администратору, он обновит ваш город.", main_menu())
        else:
            ask_city(user_id)
        return

    # --- Оценка склада (работает в любой момент) ---
    if cmd == "rate":
        val = payload.get("val")
        if isinstance(val, int) and 1 <= val <= 10:
            handle_rate(user_id, val)
        else:
            send(user_id, "Выберите действие 👇", main_menu())
        return
    if cmd == "skiprate":
        handle_rate(user_id, 0)
        return

    # --- Глобальные кнопки-действия (не сбрасывают, а управляют диалогом) ---
    if cmd == "cancel":
        pop_state(user_id)
        send(user_id, "Хорошо, отменил 🙂 Чистый лист!",
             admin_keyboard() if is_admin(user_id) else main_menu())
        return
    if cmd == "menu":
        pop_state(user_id)
        send_menu(user_id)
        return
    if cmd == "nocomment":
        st = get_state(user_id)
        if st and st.get("type") == "decision":
            finish_decision(user_id, st, None)
        else:
            send(user_id, "Здесь нет активного решения — откройте карточку заявки "
                          "через «📥 Заявки» в админ-панели.",
                 admin_keyboard() if is_admin(user_id) else None)
        return
    if cmd == "nophoto":
        st = get_state(user_id)
        if st and st.get("type") == "intake" and st.get("step") == "photo":
            pop_state(user_id)
            req_id = save_request(user_id, "intake", "-", 0, st.get("text", ""),
                                  photo=None, urgency="срочная", status="на рассмотрении")
            send(user_id, "Отправил! Администраторы уже видят вашу проблему 📨\n"
                          "Если появятся детали — оформите ещё раз или напишите в «💬 Задать вопрос».",
                 main_menu())
            notify_admins(
                f"📥 Проблема с поступлением товара №{req_id} "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n"
                f"{st.get('text', '')}\n\n(без фото)",
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "intake"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
        elif st and st.get("type") == "infoanswer" and st.get("step") == "photo":
            req_id = st["req_id"]
            pop_state(user_id)
            with db_lock:
                db.execute("UPDATE requests SET status='отвечен' WHERE id=?", (req_id,))
                db.commit()
            send(user_id, "Ответ отправлен, спасибо! 🙌", main_menu())
            notify_admins(
                f"📨 Ответ на запрос информации №{req_id} от vk.com/id{user_id}:\n\n{st['text']}"
            )
        elif st and st.get("type") == "maintenance" and st.get("step") == "photo":
            pop_state(user_id)
            req_id = save_request(user_id, "maintenance", st["item"], 0, st["reason"],
                                  photo=None, urgency="срочная", status="на рассмотрении")
            send(user_id, f"Заявка №{req_id} отправлена ✅ Админы уже видят её.",
                 main_menu())
            notify_admins(
                f"🔧 Требуется техническое обслуживание! Заявка №{req_id} "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n"
                f"🚜 {st['item']}\n💬 {st['reason'][:300]}\n(без фото)",
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "maint"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
        else:
            send(user_id, "Выберите действие 👇", main_menu())
        return

    # --- Выбор города для рассылки (не сбрасывает состояние рассылки!) ---
    if cmd == "masscity":
        if not is_admin(user_id):
            return
        st = get_state(user_id)
        city = payload.get("val")
        if (st and st.get("type") == "massmail" and st.get("step") == "city"
                and city in (CITIES + ["все"])):
            st["city"] = city
            st["step"] = "compose"
            set_state(user_id, st)
            whom = "всем сотрудникам" if city == "все" else f"сотрудникам «{city}»"
            send(user_id, f"📣 Пишем рассылку для {whom}.\n"
                          f"Наберите текст сообщения (при необходимости прикрепите "
                          f"фото или файл скрепкой 📎) и отправьте — я разошлю его.",
                 cancel_kb())
        else:
            send(user_id, "Начните рассылку через «⚙️ Админ-панель» → «📣 Рассылка».",
                 admin_keyboard())
        return

    # --- Начало сдачи фото (перезаписывает только фото-состояние) ---
    if cmd == "startphotos":
        kind = payload.get("kind", "morning")
        if kind not in ("morning", "forklift"):
            kind = "morning"
        start_photo_flow(user_id, kind)
        return

    # --- Отказ: не моя смена / не работник склада ---
    if cmd == "notmine":
        kind = payload.get("kind", "morning")
        if kind not in ("morning", "forklift"):
            kind = "morning"
        save_photo_decline(msk_now().strftime("%Y-%m-%d"), kind, user_id)
        st = get_state(user_id)
        if st and st.get("type") in ("photo_morning", "photo_forklift"):
            pop_state(user_id)
        send(user_id, "Понял, отметил: сегодня фото сдаёт кто-то другой 🙂",
             main_menu())
        return

    # --- Обслуживание техники ---
    if cmd == "maintenance":
        set_state(user_id, {"type": "maintenance", "step": "tech"})
        send(user_id, "🔧 Какая техника требует обслуживания?", maintenance_keyboard(user_id))
        return
    if cmd == "mainttech":
        st = get_state(user_id)
        if st and st.get("type") == "maintenance" and st.get("step") == "tech":
            st["item"] = payload.get("val", "Другая техника")
            st["step"] = "text"
            set_state(user_id, st)
            send(user_id, f"✍️ Опишите проблему с «{st['item']}»: что не так и когда заметили.",
                 cancel_kb())
        else:
            send(user_id, "Начните через «🔧 Обслуживание техники» в меню.", main_menu())
        return

    # --- Кнопки, начинающие новый диалог (сбрасывают текущий) ---
    if cmd and cmd not in ("urgency",):
        pop_state(user_id)

    if cmd == "help":
        send(user_id, HELP_TEXT, main_menu())
        return

    # --- Кнопки создания заявок ---
    if cmd in ("writeoff", "supply"):
        set_state(user_id, {"type": cmd, "step": "urgency"})
        send(user_id, "⏰ Насколько срочно нужно решение?", urgency_keyboard(cmd))
        return
    if cmd == "intake":
        set_state(user_id, {"type": "intake", "step": "text"})
        send(user_id, "📥 Расскажите, что случилось с поступлением: что ожидали, "
                      "что пришло фактически (расхождения, недостача, повреждения).",
             cancel_kb())
        return
    if cmd == "feedback":
        set_state(user_id, {"type": "feedback", "step": "text"})
        send(user_id, "🗣 Ваши идеи, замечания и пожелания — всё это нужно для "
                      "улучшения работы. Пишите как есть, админы прочитают.",
             cancel_kb())
        return
    if cmd == "question":
        set_state(user_id, {"type": "question", "step": "text"})
        send(user_id, "💬 Пишите вопрос — передам администратору, а ответ пришлю вам сюда.",
             cancel_kb())
        return

    # --- Выбор срочности ---
    if cmd == "urgency":
        st = get_state(user_id)
        t = payload.get("t")
        if (not st or st.get("step") != "urgency") and t in ("writeoff", "supply", "question"):
            print(f"  Состояние потеряно, восстанавливаю по payload: t={t}")
            prev_text = st.get("text", "") if st else ""
            st = {"type": t, "step": "urgency", "text": prev_text}
        if st and st.get("step") == "urgency":
            st["urgency"] = payload.get("val", "обычная")
            if st["type"] == "question":
                req_id = save_request(user_id, "question", st.get("text", "")[:200], 0, "",
                                      urgency=st["urgency"])
                pop_state(user_id)
                send(user_id, f"Отлично! Вопрос №{req_id} улетел администратору "
                              f"({urgency_label(st['urgency'])}) 📨\n"
                              f"Ответ придёт в этот диалог — ждите.", main_menu())
                notify_admins(
                    f"💬 Вопрос №{req_id} ({urgency_label(st['urgency'])}) "
                    f"от vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n{st.get('text', '')}",
                    keyboard={"one_time": False, "buttons": [
                        [_btn("✏️ Ответить", {"cmd": "reply", "id": req_id}, "primary")]
                    ]},
                )
            else:
                st["step"] = "item"
                set_state(user_id, st)
                what = ("📦 Что списываем? Напишите название товара:"
                        if st["type"] == "writeoff"
                        else "🧴 Какой расходник нужен? Напишите название:")
                send(user_id, what, cancel_kb())
        else:
            send(user_id, "Выберите действие 👇", main_menu())
        return

    if cmd == "my":
        rows = db.execute(
            "SELECT id, type, item, qty, status, photo, urgency, admin_comment, reason FROM requests "
            "WHERE user_id=? AND type!='info_request' ORDER BY id DESC LIMIT 20",
            (user_id,),
        ).fetchall()
        inforeq_rows = db.execute(
            "SELECT id, reason, status, urgency FROM requests "
            "WHERE user_id=? AND type='info_request' ORDER BY id DESC LIMIT 10",
            (user_id,),
        ).fetchall()
        lines = []
        for r in rows:
            mark = " 📷" if r[5] else ""
            line = (f"━━━━━━━━━━━━━━\n"
                    f"🗂 №{r[0]}{mark} · {status_label(r[4])}\n"
                    f"{urgency_label(r[6])} · {human_type(r[1])}")
            if r[2] and r[2] != "-":
                line += f"\n📦 {r[2]} × {r[3]}"
            if r[1] in ("intake", "feedback", "maintenance") and r[8]:
                line += f"\n💬 {r[8][:150]}"
            if r[7]:
                line += f"\n💬 Комментарий: {r[7][:150]}"
            lines.append(line)
        for r in inforeq_rows:
            lines.append(f"━━━━━━━━━━━━━━\n"
                         f"✉️ №{r[0]} · {status_label(r[2])}\n"
                         f"{urgency_label(r[3])} · Запрос информации: {r[1]}")
        if not lines:
            send(user_id, "Пока пусто: заявок и запросов у вас нет. "
                          "Самое время что-нибудь оформить 🙂", main_menu())
            return
        my_kb = main_menu()
        for r in inforeq_rows:
            if r[2] != "отвечен":
                my_kb["buttons"].append(
                    [_btn(f"✍️ Ответить №{r[0]}",
                          {"cmd": "answerinfo", "id": r[0]}, "primary")])
        send(user_id, "📋 Ваши обращения:\n\n" + "\n".join(lines), my_kb)
        return

    # --- Кнопки админа ---
    if cmd in ("admin", "pending", "approve", "reject", "reply", "inforeq",
               "myinforeq", "userlist", "massmail", "cities", "manageusers",
               "card", "cardback", "intakelist", "fblist", "questions", "intakedone",
               "maintlist", "maintdone"):
        handle_admin_command(user_id, payload)
        return

    # --- Смена города сотруднику (только админ) ---
    if cmd == "adminsetcity":
        if not is_admin(user_id):
            send(user_id, "⚙️ Смена города — функция администратора.")
            return
        city = payload.get("val")
        uid = payload.get("id")
        if city in CITIES and uid:
            set_city(int(uid), city)
            send(user_id, f"Готово! Сотруднику vk.com/id{uid} присвоен город «{city}» 🏙",
                 admin_keyboard())
            try:
                send(int(uid), f"ℹ️ Администратор обновил ваш город: теперь это {city}.")
            except Exception:
                pass
        else:
            send(user_id, "Не получилось — попробуйте ещё раз через «⚙️ Админ-панель» → «🏙 Города».",
                 admin_keyboard())
        return

    # --- Блокировка / разблокировка сотрудника (только админ) ---
    if cmd in ("blockdo", "unblockdo"):
        if not is_admin(user_id):
            send(user_id, "⚙️ Это функция администратора.")
            return
        uid = payload.get("id")
        if uid:
            set_blocked(int(uid), cmd == "blockdo")
            send(user_id, f"Готово! vk.com/id{uid} — "
                          f"{'заблокирован 🚫' if cmd == 'blockdo' else 'доступ возвращён ✅'}",
                 admin_keyboard())
        else:
            send(user_id, "Не получилось — попробуйте ещё раз через «⚙️ Админ-панель».",
                 admin_keyboard())
        return

    # --- Кнопка ответа на запрос информации ---
    if cmd == "answerinfo":
        req_id = payload.get("id")
        row = db.execute(
            "SELECT id FROM requests WHERE id=? AND type='info_request' AND user_id=?",
            (req_id, user_id),
        ).fetchone()
        if not row:
            send(user_id, f"Запрос №{req_id} не нашёлся или адресован не вам.")
            return
        set_state(user_id, {"type": "infoanswer", "step": "text", "req_id": req_id})
        send(user_id, f"✏️ Пишите ответ на запрос №{req_id}.", cancel_kb())
        return

    st = get_state(user_id)

    # --- Ответ админа текстом (запасной способ для вопросов) ---
    if not st and text.lower().startswith("ответ ") and is_admin(user_id):
        parts = text.split(maxsplit=2)
        if len(parts) == 3 and parts[1].isdigit():
            req_id, answer_text = int(parts[1]), parts[2]
            row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
            if row:
                try:
                    send(row[0], f"📬 Ответ на ваш вопрос №{req_id}:\n\n{answer_text}")
                    with db_lock:
                        db.execute("UPDATE requests SET status='отвечен' WHERE id=?", (req_id,))
                        db.commit()
                    send(user_id, f"Ответ на №{req_id} отправлен ✅")
                except Exception:
                    send(user_id, "Увы, ответ не ушёл — пользователь не писал боту первым.")
                return

    if st:
        # Текстовая «отмена» — запасной способ, теперь есть и кнопка
        if text.lower() == "отмена":
            pop_state(user_id)
            send(user_id, "Хорошо, отменил 🙂 Чистый лист!",
                 admin_keyboard() if is_admin(user_id) else main_menu())
            return

        # --- Сдача фото по задачам (каждое фото сразу уходит админам) ---
        if st.get("type") in ("photo_morning", "photo_forklift") and st.get("step") == "slot":
            photos = extract_photos(obj)
            if not photos:
                send(user_id, "Фото не увидел 🙂 Прикрепите снимок к сообщению (скрепка 📎).",
                     cancel_kb([_btn("🙈 Не моя смена",
                                     {"cmd": "notmine", "kind": st["kind"]}, "secondary")]))
                return
            kind = st["kind"]
            idx = st["idx"]
            total = len(st["slots"])
            label = st["labels"][idx]
            save_photo_task(user_id, kind, st["slots"][idx], msg_id)
            notify_admins(
                f"📷 Фото-отчёт ({photo_kind_label(kind)}) — слот {idx + 1}/{total}: {label}\n"
                f"👤 vk.com/id{user_id} ({get_city(user_id) or 'город не указан'})\n"
                f"📷 Фото — в пересланном сообщении.",
                forward=[msg_id],
            )
            idx += 1
            if idx >= total:
                pop_state(user_id)
                send(user_id, "Спасибо! Все фото собраны ✅\nТак держать!", main_menu())
                notify_admins(
                    f"✅ Набор собран полностью ({photo_kind_label(kind)}) — "
                    f"vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}), "
                    f"всего {total} фото."
                )
            else:
                st["idx"] = idx
                set_state(user_id, st)
                send(user_id,
                     f"Принято ✅ Слот {idx + 1} из {total}: {st['labels'][idx]}\n"
                     f"Прикрепите следующее фото (скрепка 📎).",
                     cancel_kb([_btn("🙈 Не моя смена",
                                     {"cmd": "notmine", "kind": kind}, "secondary")]))
            return

        # --- Массовая рассылка ---
        if st["type"] == "massmail":
            if st["step"] == "city":
                # сюда попадём, только если админ написал текстом вместо кнопки
                send(user_id, "Выберите город кнопкой ниже 🏙", mass_city_keyboard())
                return
            if st["step"] == "compose":
                city = st["city"]
                atts = reupload_photos(obj)
                if atts:
                    delivered, total = broadcast(
                        f"📣 Рассылка от администратора:\n\n{text}",
                        city=city,
                        attachment=atts,
                    )
                    how = "Фото приложено к каждому сообщению."
                elif extract_attachments(obj):
                    delivered, total = broadcast(
                        f"📣 Рассылка от администратора:\n\n{text}",
                        city=city,
                        forward=[msg_id],
                    )
                    how = "Перезалив не удался — фото ушло пересланным сообщением."
                else:
                    delivered, total = broadcast(
                        f"📣 Рассылка от администратора:\n\n{text}",
                        city=city,
                    )
                    how = "Обратите внимание: вложений в сообщении не было."
                pop_state(user_id)
                send(user_id,
                     f"Готово! Рассылка доставлена: {delivered} из {total} "
                     f"({city if city != 'все' else 'все города'}) 📤\n{how}",
                     admin_keyboard())
                return

        # --- Обслуживание техники: текст ---
        if st["type"] == "maintenance" and st["step"] == "text":
            st["reason"] = text[:800]
            st["step"] = "photo"
            set_state(user_id, st)
            send(user_id, "📷 Приложите фото проблемы (скрепка 📎) — оно поможет мастеру. "
                          "Если фото нет — кнопка ниже.",
                 cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
            return
        # --- Обслуживание техники: фото ---
        if st["type"] == "maintenance" and st["step"] == "photo":
            photos = extract_photos(obj)
            photo = photos[0] if photos else None
            if not photo:
                send(user_id, "Прикрепите фото или отправьте без него — кнопкой ниже.",
                     cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
                return
            pop_state(user_id)
            req_id = save_request(user_id, "maintenance", st["item"], 0, st["reason"],
                                  photo=photo, urgency="срочная", status="на рассмотрении",
                                  msg_id=msg_id)
            send(user_id, f"Заявка №{req_id} на обслуживание «{st['item']}» отправлена ✅\n"
                          f"Админы уже видят её и отреагируют.", main_menu())
            notify_admins(
                f"🔧 Требуется техническое обслуживание! Заявка №{req_id} "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n"
                f"🚜 {st['item']}\n💬 {st['reason'][:300]}\n"
                f"📷 Фото — во вложенном пересланном сообщении.",
                forward=[msg_id],
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "maint"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
            return

        # --- Управление доступом: выбор сотрудника ---
        if st["type"] == "manageusers" and st["step"] == "pick":
            targets = st.get("targets", {})
            uid = None
            if text.strip().isdigit() and text.strip() in targets:
                uid = int(targets[text.strip()])
            else:
                guess = parse_user_id(text)
                if guess:
                    row = db.execute("SELECT 1 FROM users WHERE user_id=?", (guess,)).fetchone()
                    if row:
                        uid = guess
            if not uid:
                send(user_id, "Не понял 🙂 Введите номер из списка или ID пользователя.",
                     cancel_kb())
                return
            blk = is_blocked(uid)
            st["target_uid"] = uid
            st["step"] = "toggle"
            set_state(user_id, st)
            kb = {"one_time": True, "buttons": [
                [_btn("✅ Разблокировать", {"cmd": "unblockdo", "id": uid}, "positive")
                 if blk else
                 _btn("🚫 Заблокировать", {"cmd": "blockdo", "id": uid}, "negative")],
                [_btn("↩️ Отмена", {"cmd": "cancel"}, "negative")],
            ]}
            send(user_id, f"Сотрудник vk.com/id{uid} "
                          f"{'заблокирован — можно вернуть доступ' if blk else 'активен'}.",
                 kb)
            return

        # --- Смена города сотруднику: выбор номера ---
        if st["type"] == "setcityadmin" and st["step"] == "target":
            targets = st.get("targets", {})
            uid = None
            if text.strip().isdigit() and text.strip() in targets:
                uid = int(targets[text.strip()])
            else:
                guess = parse_user_id(text)
                if guess in all_users():
                    uid = guess
            if not uid:
                send(user_id, "Не понял 🙂 Введите номер из списка или ID пользователя.",
                     cancel_kb())
                return
            st["target_uid"] = uid
            st["step"] = "pickcity"
            set_state(user_id, st)
            send(user_id, f"Выбираем город для vk.com/id{uid}:",
                 admin_city_keyboard(uid))
            return

        # --- Решение по заявке: комментарий ---
        if st["type"] == "decision" and st["step"] == "comment":
            comment = None if text.lower() == "без комментария" else text[:500]
            finish_decision(user_id, st, comment)
            return

        # --- Админ создаёт запрос информации ---
        if st["type"] == "inforeq" and st["step"] == "target":
            targets = st.get("targets", {})
            target = 0
            if text.strip().isdigit() and text.strip() in targets:
                target = int(targets[text.strip()])
            else:
                guess = parse_user_id(text)
                if guess and (guess in all_users() or guess not in [int(v) for v in targets.values()]):
                    target = guess
            if not target or target < 1:
                send(user_id, "Не понял 🙂 Введите номер из списка (например: 1) или ID пользователя.",
                     cancel_kb())
                return
            st["target"] = target
            st["step"] = "text"
            set_state(user_id, st)
            send(user_id, f"Адресат — vk.com/id{target}. Теперь напишите текст запроса:",
                 cancel_kb())
            return
        if st["type"] == "inforeq" and st["step"] == "text":
            target = st["target"]
            pop_state(user_id)
            req_id = save_request(target, "info_request",
                                  f"от vk.com/id{user_id}", 0, text[:500],
                                  urgency="срочная", creator=user_id)
            send(user_id, f"Запрос №{req_id} отправлен vk.com/id{target} 📨", admin_keyboard())
            try:
                send(target,
                     f"✉️ Запрос информации №{req_id} от администратора:\n\n{text}\n\n"
                     f"Ответьте кнопкой ниже — можно приложить фото 📎",
                     keyboard={"one_time": False, "buttons": [
                         [_btn("✍️ Ответить", {"cmd": "answerinfo", "id": req_id}, "primary")]
                     ]})
            except Exception as e:
                print(f"  Ошибка доставки запроса: {e}")
                send(user_id, f"Не получилось доставить запрос vk.com/id{target}: "
                              f"пользователь ещё не писал боту первым.")
            return

        # --- Проблема с поступлением товара ---
        if st["type"] == "intake" and st["step"] == "text":
            st["text"] = text[:800]
            st["step"] = "photo"
            set_state(user_id, st)
            send(user_id, "Спасибо! Если есть фото товара, этикетки или накладной — "
                          "прикрепите (скрепка 📎). Если фото нет — кнопка ниже.",
                 cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
            return
        if st["type"] == "intake" and st["step"] == "photo":
            photos = extract_photos(obj)
            photo = photos[0] if photos else None
            if not photo:
                send(user_id, "Прикрепите фото к сообщению (скрепка 📎) "
                              "или отправьте без фото — кнопкой ниже.",
                     cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
                return
            pop_state(user_id)
            req_id = save_request(user_id, "intake", "-", 0, st.get("text", ""),
                                  photo=photo, urgency="срочная",
                                  status="на рассмотрении", msg_id=msg_id)
            send(user_id, "Отправил с фото! Администраторы уже видят проблему 📨", main_menu())
            notify_admins(
                f"📥 Проблема с поступлением товара №{req_id} "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n"
                f"{st.get('text', '')}\n"
                f"📷 Фото — во вложенном пересланном сообщении.",
                forward=[msg_id],
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "intake"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
            return

        # --- Обратная связь ---
        if st["type"] == "feedback" and st["step"] == "text":
            pop_state(user_id)
            req_id = save_request(user_id, "feedback", "-", 0, text[:800],
                                  status="принято")
            send(user_id, "Спасибо, что не остались в стороне! 🙏 Ваше сообщение "
                          "ушло команде — обратная связь помогает нам становиться лучше.",
                 main_menu())
            notify_admins(
                f"🗣 Обратная связь №{req_id} "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n{text[:800]}",
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "fb"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
            return

        # --- Пользователь отвечает на запрос информации ---
        if st["type"] == "infoanswer" and st["step"] == "text":
            st["text"] = text[:500]
            st["step"] = "photo"
            set_state(user_id, st)
            send(user_id, "Супер! Теперь можно приложить фото (скрепка 📎), "
                          "а если оно не нужно — кнопка ниже.",
                 cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
            return
        if st["type"] == "infoanswer" and st["step"] == "photo":
            photos = extract_photos(obj)
            photo = photos[0] if photos else None
            if not photo:
                send(user_id, "Прикрепите фото к сообщению (скрепка 📎) "
                              "или отправьте ответ без фото — кнопкой ниже.",
                     cancel_kb([_btn("📨 Отправить без фото", {"cmd": "nophoto"}, "positive")]))
                return
            req_id = st["req_id"]
            pop_state(user_id)
            with db_lock:
                db.execute("UPDATE requests SET status='отвечен', msg_id=? WHERE id=?",
                           (msg_id, req_id))
                db.commit()
            send(user_id, "Ответ отправлен, спасибо! 🙌", main_menu())
            notify_admins(
                f"📨 Ответ на запрос информации №{req_id} от vk.com/id{user_id} "
                f"({get_city(user_id) or 'город не указан'}):\n\n{st['text']}",
                forward=[msg_id],
            )
            return

        # --- Ответ админа на вопрос (кнопкой) ---
        if st["type"] == "answer" and st["step"] == "text":
            req_id = st["req_id"]
            pop_state(user_id)
            row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
            if row:
                try:
                    send(row[0], f"📬 Ответ на ваш вопрос №{req_id}:\n\n{text}")
                    with db_lock:
                        db.execute("UPDATE requests SET status='отвечен' WHERE id=?", (req_id,))
                        db.commit()
                    send(user_id, f"Ответ на №{req_id} отправлен ✅", admin_keyboard())
                except Exception:
                    send(user_id, "Увы, ответ не ушёл — пользователь не писал боту первым.",
                         admin_keyboard())
            else:
                send(user_id, f"Хм, вопрос №{req_id} не нашёлся.", admin_keyboard())
            return

        # --- Вопрос сотрудника ---
        if st["type"] == "question" and st["step"] == "text":
            st["text"] = text
            st["step"] = "urgency"
            set_state(user_id, st)
            send(user_id, "⏰ Насколько срочно нужен ответ?", urgency_keyboard())
            return

        # --- Заявка: название ---
        if st["step"] == "item":
            st.update(item=text[:200], step="qty")
            set_state(user_id, st)
            send(user_id, f"Записал: «{text[:200]}» ✍️\nСколько единиц? Введите число:",
                 cancel_kb())
            return
        # --- Заявка: количество ---
        if st["step"] == "qty":
            if not text.isdigit():
                send(user_id, "Мне нужно число 🙂 Например: 5", cancel_kb())
                return
            st.update(qty=int(text), step="reason")
            set_state(user_id, st)
            send(user_id, "✍️ Напишите причину и отдел одним сообщением:", cancel_kb())
            return
        # --- Заявка: причина ---
        if st["step"] == "reason":
            if st["type"] == "writeoff":
                st.update(reason=text[:500], step="photo")
                set_state(user_id, st)
                send(user_id, "📸 Остался последний шаг — фото!\n"
                              "Прикрепите снимок товара, этикетки или накладной (скрепка 📎). "
                              "Для списания это обязательно.",
                     cancel_kb())
                return
            pop_state(user_id)
            req_id = save_request(user_id, st["type"], st["item"], st["qty"],
                                  text[:500], urgency=st.get("urgency", "обычная"))
            send(user_id, f"Готово! Заявка №{req_id} улетела на согласование ✅\n"
                          f"Как только администратор решит — сразу сообщу вам.",
                 main_menu())
            notify_admins(
                f"🆕 Новая заявка №{req_id} ({urgency_label(st.get('urgency', 'обычная'))}) "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n"
                f"📦 {st['item']} × {st['qty']}\n"
                f"💬 Причина: {text[:200]}",
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "pending"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
            return
        # --- Заявка на списание: фото ---
        if st["step"] == "photo":
            photos = extract_photos(obj)
            print(f"  Фото в сообщении: {photos or 'нет'}")
            if not photos:
                send(user_id, "Фото не увидел 🙂 Прикрепите снимок к сообщению (скрепка 📎). "
                              "Для списания фото обязательно.",
                     cancel_kb())
                return
            pop_state(user_id)
            req_id = save_request(user_id, st["type"], st["item"], st["qty"],
                                  st["reason"], photos[0], st.get("urgency", "обычная"),
                                  msg_id=msg_id)
            send(user_id, f"Готово! Заявка №{req_id} создана с фото ✅\n"
                          f"О решении сообщу здесь же — ждите.", main_menu())
            notify_admins(
                f"🆕 Новая заявка №{req_id} ({urgency_label(st.get('urgency', 'обычная'))}) "
                f"— vk.com/id{user_id} ({get_city(user_id) or 'город не указан'}):\n\n"
                f"📦 {st['item']} × {st['qty']}\n"
                f"💬 Причина: {st['reason'][:200]}\n"
                f"📷 Фото — во вложенном пересланном сообщении.",
                forward=[msg_id],
                keyboard={"one_time": False, "buttons": [
                    [_btn(f"👁 Карточка №{req_id}",
                          {"cmd": "card", "id": req_id, "back": "pending"}, "secondary")],
                    back_to_menu_row(),
                ]},
            )
            return
        print(f"  Странное состояние у {user_id}: {st}")

    send_menu(user_id)


# ---------- Планировщик рабочего дня ----------
def scheduler_loop():
    while True:
        try:
            now = msk_now()
            day = now.strftime("%Y-%m-%d")
            sched = SCHEDULE.get(now.weekday())
            if sched:
                start_h, start_m, end_h, end_m = sched
                start_t = now.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
                end_t = now.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
                end_notify_t = end_t - timedelta(minutes=END_OFFSET_MIN)
                if now >= start_t and not was_sent(day, "start"):
                    mark_sent(day, "start")
                    print(f"  Рассылка: начало рабочего дня {day}")
                    broadcast(START_DAY_TEXT)
                if now >= end_notify_t and not was_sent(day, "end"):
                    mark_sent(day, "end")
                    print(f"  Рассылка: конец рабочего дня {day} "
                          f"(за {END_OFFSET_MIN} мин до {end_h:02d}:{end_m:02d})")
                    broadcast(END_DAY_TEXT, keyboard=rating_keyboard())
                # --- Фото-задачи ---
                if now >= start_t:
                    if not was_sent(day, "photo_task"):
                        mark_sent(day, "photo_task")
                        print(f"  Рассылка: задача утренних фото {day}")
                        for uid in all_users():
                            if not is_admin(uid):
                                send_photo_task(uid, "morning")
                                time.sleep(0.4)
                    if is_forklift_day(day) and not was_sent(day, "forklift_task"):
                        mark_sent(day, "forklift_task")
                        print(f"  Рассылка: задача фото погрузчиков {day}")
                        for uid in all_users():
                            if not is_admin(uid):
                                send_photo_task(uid, "forklift")
                                time.sleep(0.4)
                    for i, (h, m) in enumerate(REMIND_TIMES, 1):
                        rt = now.replace(hour=h, minute=m, second=0, microsecond=0)
                        if now >= rt and not was_sent(day, f"photo_remind_{i}"):
                            mark_sent(day, f"photo_remind_{i}")
                            for uid, _ in photo_missing(day, "morning"):
                                send_photo_task(uid, "morning", remind=True)
                                time.sleep(0.4)
                            if is_forklift_day(day):
                                for uid, _ in photo_missing(day, "forklift"):
                                    send_photo_task(uid, "forklift", remind=True)
                                    time.sleep(0.4)
                    rh, rm = REPORT_TIME
                    rt = now.replace(hour=rh, minute=rm, second=0, microsecond=0)
                    if now >= rt and not was_sent(day, "photo_report"):
                        mark_sent(day, "photo_report")
                        report = photo_report_text(day)
                        if report:
                            notify_admins(report)
        except Exception as e:
            print(f"  Ошибка планировщика: {e}")
        time.sleep(30)


# ---------- Главный цикл ----------
print("Бот запущен. Ожидаю сообщения...")
threading.Thread(target=scheduler_loop, daemon=True).start()

for event in longpoll.listen():
    if event.type != VkBotEventType.MESSAGE_NEW:
        continue
    obj = event.obj
    if isinstance(obj, dict) and "message" in obj:
        obj = obj["message"]
    user_id = obj.get("from_id", 0)
    if user_id <= 0:
        continue
    text = (obj.get("text") or "").strip()
    msg_id = obj.get("id", 0)
    try:
        payload = json.loads(obj.get("payload")) if obj.get("payload") else None
    except (ValueError, TypeError):
        payload = None
    try:
        handle_message(user_id, text, payload, obj, msg_id)
    except Exception as e:
        print(f"Ошибка обработки сообщения от {user_id}: {e}")
