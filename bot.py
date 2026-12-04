# -*- coding: utf-8 -*-
"""
Бот ВК для склада: заявки на списание (с фото), расходники, вопросы,
срочность заявок, запросы информации от админа с ответом и фото,
комментарий администратора при согласовании/отклонении заявки.
Версия: 3.6 (состояние в БД, фото через пересылку, защита от пустых решений)
"""

import os
import re
import sys
import json
import sqlite3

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

# Состояние диалогов — в базе, чтобы переживать перезапуски контейнера
db.execute("CREATE TABLE IF NOT EXISTS bot_state (user_id INTEGER PRIMARY KEY, data TEXT)")
db.commit()

def get_state(user_id):
    row = db.execute("SELECT data FROM bot_state WHERE user_id=?", (user_id,)).fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            return None
    return None

def set_state(user_id, st):
    try:
        db.execute(
            "INSERT INTO bot_state (user_id, data) VALUES (?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
            (user_id, json.dumps(st, ensure_ascii=False)),
        )
        db.commit()
    except Exception as e:
        # Запасной путь для старых версий SQLite без ON CONFLICT
        print(f"  set_state: ON CONFLICT не сработал ({e}), пробую REPLACE")
        try:
            db.execute("REPLACE INTO bot_state (user_id, data) VALUES (?,?)",
                       (user_id, json.dumps(st, ensure_ascii=False)))
            db.commit()
        except Exception as e2:
            print(f"  set_state ОШИБКА: {e2}")

def pop_state(user_id):
    try:
        db.execute("DELETE FROM bot_state WHERE user_id=?", (user_id,))
        db.commit()
    except Exception as e:
        print(f"  pop_state ОШИБКА: {e}")

# ---------- VK ----------
print("Стартовая проверка:")
print("  ВЕРСИЯ КОДА: 3.6 — состояние в БД + защита от пустых решений")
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
    print("Проверьте: 1) токен действителен; 2) VK_GROUP_ID — число без 'club';")
    print("3) Long Poll API включён в сообществе.")
    raise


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


def admin_keyboard():
    buttons = [[_btn("📥 Заявки на согласование", {"cmd": "pending"}, "primary")],
               [_btn("✉️ Запрос информации", {"cmd": "inforeq"}, "secondary"),
                _btn("📨 Мои запросы", {"cmd": "myinforeq"}, "secondary")]]
    pending = db.execute(
        "SELECT id FROM requests WHERE status='на согласовании' AND type!='info_request' "
        "ORDER BY id LIMIT 5"
    ).fetchall()
    for (req_id,) in pending:
        buttons.append([
            _btn(f"✅ №{req_id}", {"cmd": "approve", "id": req_id}, "positive"),
            _btn(f"❌ №{req_id}", {"cmd": "reject", "id": req_id}, "negative"),
        ])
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


# ---------- Логика ----------
def is_admin(user_id):
    return user_id in ADMIN_IDS


def save_request(user_id, req_type, item, qty, reason, photo=None,
                 urgency="обычная", creator=None):
    cur = db.execute(
        "INSERT INTO requests (user_id, type, item, qty, reason, photo, urgency, creator) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (user_id, req_type, item, qty, reason, photo, urgency, creator),
    )
    db.commit()
    return cur.lastrowid


def human_type(t):
    return {"writeoff": "Списание", "supply": "Расходники", "question": "Вопрос",
            "info_request": "Запрос информации"}.get(t, t)


def urgency_label(u):
    return {"обычная": "⚪ обычная", "срочная": "🔶 срочная",
            "очень срочно": "🔴 ОЧЕНЬ СРОЧНО"}.get(u, u or "обычная")


def parse_user_id(text):
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else 0


def show_pending(admin_id):
    rows = db.execute(
        "SELECT id, type, item, qty, reason, user_id, photo, urgency FROM requests "
        "WHERE status='на согласовании' AND type!='info_request' ORDER BY id"
    ).fetchall()
    if not rows:
        send(admin_id, "Новых заявок на согласование нет ✅", admin_keyboard())
        return
    lines = []
    for r in rows:
        mark = " 📷" if r[6] else ""
        lines.append(f"№{r[0]}{mark} | {urgency_label(r[7])} | {human_type(r[1])} | "
                     f"{r[2]} x{r[3]} | причина: {r[4]} | от vk.com/id{r[5]}")
    send(admin_id, "Заявки на согласование:\n\n" + "\n\n".join(lines), admin_keyboard())


def show_my_info_requests(admin_id):
    rows = db.execute(
        "SELECT id, user_id, reason, status FROM requests "
        "WHERE type='info_request' AND creator=? ORDER BY id DESC LIMIT 10",
        (admin_id,),
    ).fetchall()
    if not rows:
        send(admin_id, "Вы ещё не отправляли запросов информации.", admin_keyboard())
        return
    lines = [f"№{r[0]} | vk.com/id{r[1]} | {r[3]} | запрос: {r[2][:100]}" for r in rows]
    send(admin_id, "Ваши запросы информации:\n\n" + "\n\n".join(lines), admin_keyboard())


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
    elif cmd == "inforeq":
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        set_state(admin_id, {"type": "inforeq", "step": "target"})
        send(admin_id, "Кому отправить запрос? Введите ID пользователя:\n"
                       "(vk.com/id210335345 или просто 210335345)\n"
                       "(Отменить: «отмена»)")
    elif cmd == "myinforeq":
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        show_my_info_requests(admin_id)
    elif cmd == "reply":
        if not is_admin(admin_id):
            send(admin_id, "Недоступно: вы не в списке администраторов.")
            return
        req_id = payload.get("id")
        row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
        if not row:
            send(admin_id, f"Вопрос №{req_id} не найден.", admin_keyboard())
            return
        set_state(admin_id, {"type": "answer", "step": "text", "req_id": req_id})
        send(admin_id, f"Введите текст ответа на вопрос №{req_id}.\n(Отменить: «отмена»)")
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
        set_state(admin_id, {
            "type": "decision", "step": "comment",
            "req_id": req_id,
            "decision": "согласована" if cmd == "approve" else "отклонена",
            "req_user": row[0], "item": row[2], "qty": row[3],
        })
        send(admin_id,
             f"Заявка №{req_id} ({row[2]} x{row[3]}): {('согласовать' if cmd == 'approve' else 'отклонить')}.\n"
             f"Введите комментарий для сотрудника (например: «товар списан, утилизируйте»)\n"
             f"или напишите «без комментария».\n(Отменить решение: «отмена»)")


def finish_decision(admin_id, st, comment_text):
    """Применяет решение админа и уведомляет сотрудника."""
    req_id = st.get("req_id")
    decision = st.get("decision")

    # Защита: если состояние потерялось — не пишем «None», а просим повторить
    if not req_id or not decision:
        print(f"  finish_decision: потеряно состояние у админа {admin_id}: {st}")
        pop_state(admin_id)
        send(admin_id,
             "Не удалось применить решение — бот потерял контекст заявки.\n"
             "Нажмите кнопку ✅ или ❌ напротив нужной заявки ещё раз и введите комментарий.",
             admin_keyboard())
        return

    db.execute("UPDATE requests SET status=?, admin_comment=? WHERE id=?",
               (decision, comment_text or None, req_id))
    db.commit()
    tail = f"\n\n💬 Комментарий администратора: {comment_text}" if comment_text else ""
    send(admin_id, f"Заявка №{req_id}: {decision}.", admin_keyboard())
    try:
        send(st.get("req_user"),
             f"Ваша заявка №{req_id} ({st.get('item')} x{st.get('qty')}) — {decision}.{tail}")
    except Exception as e:
        print(f"  Не удалось уведомить сотрудника: {e}")
    pop_state(admin_id)


def handle_message(user_id, text, payload, obj, msg_id):
    cmd = payload.get("cmd") if payload else None
    print(f"Входящее: user={user_id} cmd={cmd} text={text[:60]!r} msg_id={msg_id}")

    if cmd and cmd != "urgency":
        pop_state(user_id)

    # --- Кнопки создания заявок ---
    if cmd in ("writeoff", "supply"):
        set_state(user_id, {"type": cmd, "step": "urgency"})
        send(user_id, "Насколько срочно нужно решение?", urgency_keyboard(cmd))
        return
    if cmd == "question":
        set_state(user_id, {"type": "question", "step": "text"})
        send(user_id, "Напишите ваш вопрос — передам администратору:")
        return

    # --- Выбор срочности ---
    if cmd == "urgency":
        st = get_state(user_id)
        t = payload.get("t")
        if (not st or st.get("step") != "urgency") and t in ("writeoff", "supply"):
            print(f"  Состояние потеряно, восстанавливаю по payload: t={t}")
            st = {"type": t, "step": "urgency"}
        if st and st.get("step") == "urgency":
            st["urgency"] = payload.get("val", "обычная")
            if st["type"] == "question":
                req_id = save_request(user_id, "question", st.get("text", "")[:200], 0, "",
                                      urgency=st["urgency"])
                pop_state(user_id)
                send(user_id, f"Вопрос №{req_id} отправлен ({urgency_label(st['urgency'])}). Ответ придёт сюда.")
                notify_admins(
                    f"❓ Вопрос №{req_id} ({urgency_label(st['urgency'])}) от vk.com/id{user_id}:\n{st.get('text', '')}",
                    keyboard={"one_time": False, "buttons": [
                        [_btn("✏️ Ответить", {"cmd": "reply", "id": req_id}, "primary")]
                    ]},
                )
            else:
                st["step"] = "item"
                set_state(user_id, st)
                what = "Какой товар списать?" if st["type"] == "writeoff" else "Какой расходный материал нужен?"
                send(user_id, what + "\nВведите название:\n(Отменить: «отмена»)", main_menu())
        else:
            print(f"  Срочность без активного диалога: user={user_id}, state={st}, t={t}")
            send(user_id, "Выберите действие:", main_menu())
        return

    if cmd == "my":
        rows = db.execute(
            "SELECT id, type, item, qty, status, photo, urgency, admin_comment FROM requests "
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
            line = f"№{r[0]}{mark} | {urgency_label(r[6])} | {human_type(r[1])} | {r[2]} x{r[3]} — {r[4]}"
            if r[7]:
                line += f"\n   💬 {r[7][:150]}"
            lines.append(line)
        for r in inforeq_rows:
            lines.append(f"№{r[0]} | {urgency_label(r[3])} | Запрос информации | {r[2]}")
        if not lines:
            send(user_id, "У вас пока нет заявок и запросов.")
        else:
            send(user_id, "Ваши заявки:\n" + "\n".join(lines))
        return

    # --- Кнопки админа ---
    if cmd in ("admin", "pending", "approve", "reject", "reply", "inforeq", "myinforeq"):
        handle_admin_command(user_id, payload)
        return

    # --- Кнопка ответа на запрос информации ---
    if cmd == "answerinfo":
        req_id = payload.get("id")
        row = db.execute(
            "SELECT id FROM requests WHERE id=? AND type='info_request' AND user_id=?",
            (req_id, user_id),
        ).fetchone()
        if not row:
            send(user_id, f"Запрос №{req_id} не найден или адресован не вам.")
            return
        set_state(user_id, {"type": "infoanswer", "step": "text", "req_id": req_id})
        send(user_id, f"Введите текст ответа на запрос №{req_id}:\n(Отменить: «отмена»)")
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
                    send(row[0], f"Ответ на ваш вопрос №{req_id}:\n{answer_text}")
                    send(user_id, f"Ответ на №{req_id} отправлен.")
                except Exception:
                    send(user_id, "Не удалось отправить ответ пользователю.")
                return

    if st:
        if text.lower() == "отмена":
            pop_state(user_id)
            send(user_id, "Отменено.", admin_keyboard() if is_admin(user_id) else main_menu())
            return

        # --- Решение по заявке: комментарий ---
        if st["type"] == "decision" and st["step"] == "comment":
            comment = None if text.lower() == "без комментария" else text[:500]
            finish_decision(user_id, st, comment)
            return

        # --- Админ создаёт запрос информации ---
        if st["type"] == "inforeq" and st["step"] == "target":
            target = parse_user_id(text)
            if not target or target < 1:
                send(user_id, "Не понял ID. Введите число, например: 210335345")
                return
            st["target"] = target
            st["step"] = "text"
            set_state(user_id, st)
            send(user_id, f"Адресат: vk.com/id{target}. Теперь введите текст запроса:")
            return
        if st["type"] == "inforeq" and st["step"] == "text":
            target = st["target"]
            pop_state(user_id)
            req_id = save_request(target, "info_request",
                                  f"от vk.com/id{user_id}", 0, text[:500],
                                  urgency="срочная", creator=user_id)
            send(user_id, f"Запрос информации №{req_id} отправлен vk.com/id{target}.", admin_keyboard())
            try:
                send(target,
                     f"✉️ Запрос информации №{req_id} от администратора (vk.com/id{user_id}):\n{text}\n\n"
                     f"Ответьте, пожалуйста — можно прикрепить фото.",
                     keyboard={"one_time": False, "buttons": [
                         [_btn("✍️ Ответить", {"cmd": "answerinfo", "id": req_id}, "primary")]
                     ]})
            except Exception as e:
                print(f"  Ошибка доставки запроса: {e}")
                send(user_id, f"Не удалось доставить запрос vk.com/id{target}: пользователь не писал боту первым.")
            return

        # --- Пользователь отвечает на запрос информации ---
        if st["type"] == "infoanswer" and st["step"] == "text":
            st["text"] = text[:500]
            st["step"] = "photo"
            set_state(user_id, st)
            send(user_id, "Теперь можете прикрепить фото (скрепка 📎) или напишите «отправить» без фото.")
            return
        if st["type"] == "infoanswer" and st["step"] == "photo":
            photos = extract_photos(obj)
            photo = photos[0] if photos else None
            if not photo and text.lower() != "отправить":
                send(user_id, "Прикрепите фото к сообщению или напишите «отправить», чтобы ответить без фото.")
                return
            req_id = st["req_id"]
            pop_state(user_id)
            db.execute("UPDATE requests SET status='отвечен' WHERE id=?", (req_id,))
            db.commit()
            send(user_id, f"Ответ на запрос №{req_id} отправлен. Спасибо!")
            notify_admins(
                f"📨 Ответ на запрос информации №{req_id} от vk.com/id{user_id}:\n{st['text']}",
                attachment=photo,
                forward=[msg_id] if photo else None,
            )
            return

        # --- Ответ админа на вопрос (кнопкой) ---
        if st["type"] == "answer" and st["step"] == "text":
            req_id = st["req_id"]
            pop_state(user_id)
            row = db.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
            if row:
                try:
                    send(row[0], f"Ответ на ваш вопрос №{req_id}:\n{text}")
                    send(user_id, f"Ответ на №{req_id} отправлен.", admin_keyboard())
                except Exception:
                    send(user_id, "Не удалось отправить ответ пользователю.")
            else:
                send(user_id, f"Вопрос №{req_id} не найден.", admin_keyboard())
            return

        # --- Вопрос сотрудника ---
        if st["type"] == "question" and st["step"] == "text":
            st["text"] = text
            st["step"] = "urgency"
            set_state(user_id, st)
            send(user_id, "Насколько срочно нужен ответ?", urgency_keyboard())
            return

        # --- Заявка: название ---
        if st["step"] == "item":
            st.update(item=text[:200], step="qty")
            set_state(user_id, st)
            send(user_id, "Сколько единиц? Введите число:")
            return
        # --- Заявка: количество ---
        if st["step"] == "qty":
            if not text.isdigit():
                send(user_id, "Введите количество числом, например: 5")
                return
            st.update(qty=int(text), step="reason")
            set_state(user_id, st)
            send(user_id, "Укажите причину и отдел (одним сообщением):")
            return
        # --- Заявка: причина ---
        if st["step"] == "reason":
            if st["type"] == "writeoff":
                st.update(reason=text[:500], step="photo")
                set_state(user_id, st)
                send(user_id, "Теперь прикрепите фото (товара, этикетки или накладной).\n"
                              "Фото обязательно для списания — отправьте его следующим сообщением.\n"
                              "(Отменить заявку: «отмена»)")
                return
            pop_state(user_id)
            req_id = save_request(user_id, st["type"], st["item"], st["qty"],
                                  text[:500], urgency=st.get("urgency", "обычная"))
            send(user_id, f"Заявка №{req_id} создана и отправлена на согласование ✅")
            notify_admins(
                f"Новая заявка №{req_id} ({urgency_label(st.get('urgency', 'обычная'))}): "
                f"{human_type(st['type'])} | {st['item']} x{st['qty']} "
                f"| причина: {text[:200]} | от vk.com/id{user_id}"
            )
            return
        # --- Заявка на списание: фото ---
        if st["step"] == "photo":
            photos = extract_photos(obj)
            print(f"  Фото в сообщении: {photos or 'нет'}")
            if not photos:
                send(user_id, "Фото не увидел. Прикрепите фотографию к сообщению (скрепка 📎).\n"
                              "Или напишите «отмена», чтобы отказаться от заявки.")
                return
            pop_state(user_id)
            req_id = save_request(user_id, st["type"], st["item"], st["qty"],
                                  st["reason"], photos[0], st.get("urgency", "обычная"))
            send(user_id, f"Заявка №{req_id} создана с фото ✅")
            notify_admins(
                f"Новая заявка №{req_id} ({urgency_label(st.get('urgency', 'обычная'))}): "
                f"{human_type(st['type'])} | {st['item']} x{st['qty']} "
                f"| причина: {st['reason'][:200]} | от vk.com/id{user_id}\n"
                f"📷 Фото — во вложенном пересланном сообщении.",
                forward=[msg_id],
            )
            return
        # Неизвестный шаг — напишем в лог, что состояние странное
        print(f"  Странное состояние у {user_id}: {st}")

    send(user_id, "Выберите действие:", main_menu())


# ---------- Главный цикл ----------
print("Бот запущен. Ожидаю сообщения...")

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
