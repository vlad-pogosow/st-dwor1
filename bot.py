# -*- coding: utf-8 -*-
"""
Бот ВК для склада: заявки на списание, заявки на расходники, вопросы.
Запуск: python bot.py (переменные читаются из окружения или .env)
"""

import os
import re
import sys
import json
import sqlite3

from dotenv import load_dotenv
import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType

# Логи сразу пишутся в вывод контейнера (иначе print копится в буфере)
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# ---------- Конфигурация из окружения ----------
load_dotenv()

# Токен: сначала своя переменная, потом стандартная от хостинга
VK_TOKEN = os.getenv("VK_TOKEN") or os.getenv("BOT_TOKEN", "")
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0") or 0)
ADMIN_IDS = [int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))]

# База данных: хостинг сохраняет только папку /app/data
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = "."
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "warehouse.db"))

# ---------- База данных ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""
    CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        type TEXT,          -- writeoff | supply | question
        item TEXT,
        qty INTEGER,
        reason TEXT,
        status TEXT DEFAULT 'на согласовании'
    )
""")
db.commit()

# ---------- VK ----------
print("Стартовая проверка:")
print("  VK_TOKEN задан:", "да" if VK_TOKEN else "НЕТ — проверьте переменные окружения!")
print("  VK_GROUP_ID:", GROUP_ID if GROUP_ID else "0 — НЕ задан!")
print("  ADMIN_IDS:", ADMIN_IDS or "пусто")
print("  База данных:", DB_PATH)

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

try:
    longpoll = VkBotLongPoll(vk_session, GROUP_ID)
except Exception as e:
    print("ОШИБКА подключения к ВК:", e)
    print("Проверьте: 1) VK_TOKEN действителен и имеет права 'Управление сообществом' + 'Сообщения сообщества';")
    print("2) VK_GROUP_ID — число без 'club' и минуса;")
    print("3) Long Poll API включён в сообществе (Управление -> Работа с API).")
    raise

STATE = {}  # user_id -> {"type": ..., "step": ..., "item": ..., "qty": ...}


# ---------- Клавиатуры ----------
def _btn(label, payload, color="primary"):
    return {"action": {"type": "text", "label": label,
                       "payload": json.dumps(payload)}, "color": color}


def main_menu():
    return {"one_time": False, "buttons": [
        [_btn("Списание товара", {"cmd": "writeoff"}, "negative"),
         _btn("Расходники", {"cmd": "supply"}, "positive")],
        [_btn("Мои заявки", {"cmd": "my"}),
         _btn("Задать вопрос", {"cmd": "question"}, "secondary")],
        [_btn("⚙️ Админ-панель", {"cmd": "admin"}, "secondary")],
    ]}


def admin_keyboard():
    buttons = [[_btn("📥 Заявки на согласование", {"cmd": "pending"}, "primary")]]
    pending = db.execute(
        "SELECT id FROM requests WHERE status='на согласовании' ORDER BY id LIMIT 5"
    ).fetchall()
    for (req_id,) in pending:
        buttons.append([
            _btn(f"✅ №{req_id}", {"cmd": "approve", "id": req_id}, "positive"),
            _btn(f"❌ №{req_id}", {"cmd": "reject", "id": req_id}, "negative"),
        ])
    return {"one_time": False, "buttons": buttons}


# ---------- Отправка ----------
def send(user_id, text, keyboard=None):
    params = {
        "user_id": user_id,
        "message": text,
        "random_id": vk_api.utils.get_random_id(),
    }
    if keyboard is not None:
        params["keyboard"] = json.dumps(keyboard, ensure_ascii=False)
    vk.messages.send(**params)


def notify_admins(text):
    for admin_id in ADMIN_IDS:
        try:
            send(admin_id, text)
        except Exception:
            pass  # админ не написал боту первым — ВК не даёт писать первыми


# ---------- Логика ----------
def is_admin(user_id):
    return user_id in ADMIN_IDS


def save_request(user_id, req_type, item, qty, reason):
    cur = db.execute(
        "INSERT INTO requests (user_id, type, item, qty, reason) VALUES (?,?,?,?,?)",
        (user_id, req_type, item, qty, reason),
    )
    db.commit()
    return cur.lastrowid


def human_type(t):
    return {"writeoff": "Списание", "supply": "Расходники", "question": "Вопрос"}.get(t, t)


def show_pending(admin_id):
    rows = db.execute(
        "SELECT id, type, item, qty, reason, user_id FROM requests "
        "WHERE status='на согласовании' ORDER BY id"
    ).fetchall()
    if not rows:
        send(admin_id, "Новых заявок на согласование нет ✅", admin_keyboard())
        return
    lines = []
    for r in rows:
        lines.append(f"№{r[0]} | {human_type(r[1])} | {r[2]} x{r[3]} | причина: {r[4]} | от vk.com/id{r[5]}")
    send(admin_id, "Заявки на согласование:\n\n" + "\n\n".join(lines), admin_keyboard())


def handle_admin_command(admin_id, payload):
    cmd = payload.get("cmd")
    if cmd == "admin":
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        send(admin_id, "Админ-панель:", admin_keyboard())
    elif cmd == "pending":
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        show_pending(admin_id)
    elif cmd in ("approve", "reject"):
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        req_id = payload.get("id")
        row = db.execute(
            "SELECT user_id, type, item, qty FROM requests WHERE id=?", (req_id,)
        ).fetchone()
        if not row:
            send(admin_id, f"Заявка №{req_id} не найдена.", admin_keyboard())
            return
        new_status = "согласована" if cmd == "approve" else "отклонена"
        db.execute("UPDATE requests SET status=? WHERE id=?", (new_status, req_id))
        db.commit()
        send(admin_id, f"Заявка №{req_id}: {new_status}.", admin_keyboard())
        try:
            send(row[0], f"Ваша заявка №{req_id} ({row[2]} x{row[3]}) — {new_status}.")
        except Exception:
            pass


def handle_message(user_id, text, payload):
    cmd = payload.get("cmd") if payload else None

    # --- Команды-кнопки ---
    if cmd in ("writeoff", "supply"):
        STATE[user_id] = {"type": cmd, "step": "item"}
        what = "Какой товар списать?" if cmd == "writeoff" else "Какой расходный материал нужен?"
        send(user_id, what + "\nВведите название:")
        return
    if cmd == "question":
        STATE[user_id] = {"type": "question", "step": "text"}
        send(user_id, "Напишите ваш вопрос — передам администратору:")
        return
    if cmd == "my":
        rows = db.execute(
            "SELECT id, type, item, qty, status FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 20",
            (user_id,),
        ).fetchall()
        if not rows:
            send(user_id, "У вас пока нет заявок.")
        else:
            answer = "\n".join(
                f"№{r[0]} | {human_type(r[1])} | {r[2]} x{r[3]} — {r[4]}" for r in rows
            )
            send(user_id, "Ваши заявки:\n" + answer)
        return
    if cmd in ("admin", "pending", "approve", "reject"):
        handle_admin_command(user_id, payload)
        return

    # --- Диалог создания заявки (по состоянию) ---
    st = STATE.get(user_id)
    if st:
        if st["step"] == "text" and st["type"] == "question":
            STATE.pop(user_id)
            req_id = save_request(user_id, "question", text[:200], 0, "")
            notify_admins(
                f"❓ Вопрос №{req_id} от vk.com/id{user_id}:\n{text}\n\n"
                f"Чтобы ответить, введите: ответ {req_id} <текст>"
            )
            send(user_id, f"Вопрос №{req_id} отправлен. Ответ придёт сюда.")
            return
        if st["step"] == "item":
            st.update(item=text[:200], step="qty")
            send(user_id, "Сколько единиц? Введите число:")
            return
        if st["step"] == "qty":
            if not text.isdigit():
                send(user_id, "Введите количество числом, например: 5")
                return
            st.update(qty=int(text), step="reason")
            send(user_id, "Укажите причину и отдел (одним сообщением):")
            return
        if st["step"] == "reason":
            STATE.pop(user_id)
            req_id = save_request(user_id, st["type"], st["item"], st["qty"], text[:500])
            send(user_id, f"Заявка №{req_id} создана и отправлена на согласование ✅")
            notify_admins(
                f"Новая заявка №{req_id}: {human_type(st['type'])} | {st['item']} x{st['qty']} "
                f"| причина: {text[:200]} | от vk.com/id{user_id}"
            )
            return

    # --- Ответ администратора на вопрос ---
    if text.lower().startswith("ответ ") and is_admin(user_id):
        parts = text.split(maxsplit=2)
        if len(parts) == 3 and parts[1].isdigit():
            req_id, answer_text = int(parts[1]), parts[2]
            row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
            if row:
                try:
                    send(row[0], f"Ответ на ваш вопрос №{req_id}:\n{answer_text}")
                    send(user_id, f"Ответ на №{req_id} отправлен.")
                except Exception:
                    send(user_id, "Не удалось отправить ответ пользователю.")
                return

    send(user_id, "Выберите действие:", main_menu())


# ---------- Главный цикл ----------
print("Бот запущен. Ожидаю сообщения...")

for event in longpoll.listen():
    if event.type != VkBotEventType.MESSAGE_NEW:
        continue
    obj = event.obj
    if isinstance(obj, dict) and "message" in obj:  # некоторые версии API
        obj = obj["message"]
    user_id = obj.get("from_id", 0)
    if user_id <= 0:  # игнорируем сообщения сообществ
        continue
    text = (obj.get("text") or "").strip()
    try:
        payload = json.loads(obj.get("payload")) if obj.get("payload") else None
    except (ValueError, TypeError):
        payload = None
    try:
        handle_message(user_id, text, payload)
    except Exception as e:
        print(f"Ошибка обработки сообщения от {user_id}: {e}")
