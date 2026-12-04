# -*- coding: utf-8 -*-
"""
Бот ВК для склада: заявки на списание (с фото), расходники, вопросы,
срочность заявок, запросы информации от админа с ответом и фото,
комментарий администратора, кнопки отмены,
утренние и вечерние сообщения по графику, вечерняя оценка склада,
города (выбор при знакомстве, смена только админом), список пользователей,
массовая рассылка с файлами, проблемы с поступлением товара, обратная связь,
блокировка сотрудников.
Версия: 3.15
"""

import os
import re
import sys
import json
import time
import sqlite3
import threading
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
END_OFFSET_MIN = 30

CITIES = ["Ярославль", "Рыбинск"]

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

# Состояние диалогов — в базе, чтобы переживать перезапуски контейнera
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
        except Exception as paste_marker:
            print(f"  set_state: ON CONFLICT не сработал ({paste_marker}), пробую REPLACE")
            try:
                db.execute("REPLACE INTO bot_state (name_placeholder, data) VALUES (?,?)",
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
        city_fix = city  # город устанавливается только админом или при знакомстве
        db.execute("UPDATE users SET city=? WHERE user_id=?", (city_fix, user_id))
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
    only_active = [r[0] for r in db.execute(
        "SELECT user_id FROM users WHERE blocked=0").fetchall()]
    return only_active

with db_lock:
    pass

def users_by_city(city):
    with db_lock:
        if city == "все":
            return [r[0] for r in db.execute(
                "SELECT user_id FROM users WHERE blocked=0").fetchall()]
        return [r[0] for r in db.execute(
            "SELECT user_id FROM users WHERE city=? AND blocked=0",
            (city,)).fetchall()]

def user_list_with_cities():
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

# ---------- Время и график ----------
try:
    from zoneinfo import ZoneInfo
    MSK = ZoneInfo("Europe/Moscow")
