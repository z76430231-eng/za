#!/usr/bin/env python3
"""Отправляет отчёт из outbox/report.txt в группу Telegram через бота.

Запускается в GitHub Actions при каждом изменении папки outbox/.
Токен бота берётся из секрета TG_TOKEN и нигде не печатается.

Формат outbox/report.txt (UTF-8):
    #TIME 2026.12.21 13:45:07  время по Москве; отчёт старше 3 часов не отправляется
    #PHOTO chart.png           необязательно: картинка из папки outbox/
    текст отчёта
    #END                       без этой строки файл не отправляется

Результат каждого запуска пишется в tg/status.txt одной строкой:
    время по Москве;состояние;ключ отчёта
"""
import datetime as dt
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

API = os.environ.get("TG_API_BASE", "https://api.telegram.org").rstrip("/")
TOKEN = os.environ.get("TG_TOKEN", "").strip()
ROOT = os.environ.get("TG_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTBOX = os.path.join(ROOT, "outbox")
REPORT = os.path.join(OUTBOX, "report.txt")
CHAT_FILE = os.path.join(ROOT, "tg", "chat_id.txt")
STATUS_FILE = os.path.join(ROOT, "tg", "status.txt")

MAX_AGE_HOURS = 3
CHUNK = 3500
PAUSE = float(os.environ.get("TG_PAUSE", "1"))
GREETING = ("ИИ-робот EUR/USD подключён к этой группе. "
            "Сюда будут приходить отчёты по демо-счёту.")
LOST = ("chat not found", "kicked", "not a member", "deactivated",
        "was deleted", "have no rights", "not enough rights", "chat_write_forbidden")


def msk_now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(hours=3)


def clean(text):
    """Текст для журнала и файла состояния: без токена и без переводов строк."""
    text = str(text).replace("\r", " ").replace("\n", " ").replace(";", ",")
    return text.replace(TOKEN, "***") if TOKEN else text


class TgError(Exception):
    def __init__(self, code, desc, params=None):
        super().__init__(f"{code}: {desc}")
        self.code, self.desc, self.params = code, desc or "", params or {}


class ChatLost(Exception):
    pass


def multipart(fields, files):
    boundary = uuid.uuid4().hex
    out = bytearray()
    for key, value in fields.items():
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n').encode()
        out += str(value).encode("utf-8") + b"\r\n"
    for key, (name, data, ctype) in files.items():
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; '
                f'filename="{name}"\r\nContent-Type: {ctype}\r\n\r\n').encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def call(method, fields=None, files=None, timeout=40):
    """Один запрос к Bot API. Адрес с токеном наружу не попадает."""
    if files:
        body, ctype = multipart(fields or {}, files)
    else:
        body = urllib.parse.urlencode(fields or {}).encode("utf-8")
        ctype = "application/x-www-form-urlencoded"
    for attempt in range(3):
        req = urllib.request.Request(f"{API}/bot{TOKEN}/{method}", data=body,
                                     headers={"Content-Type": ctype}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                data = json.loads(err.read().decode("utf-8"))
            except Exception:
                data = {"ok": False, "error_code": err.code, "description": f"HTTP {err.code}"}
        except Exception as err:
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise TgError(0, "нет связи с Telegram (" + type(err).__name__ + ")") from None
        if data.get("ok"):
            return data.get("result")
        code = int(data.get("error_code") or 0)
        params = data.get("parameters") or {}
        if code == 429 and attempt < 2:
            time.sleep(min(int(params.get("retry_after") or 5), 30) + 1)
            continue
        if code >= 500 and attempt < 2:
            time.sleep(3 * (attempt + 1))
            continue
        raise TgError(code, data.get("description") or "", params)
    raise TgError(0, "нет ответа от Telegram")


# ---------- файлы состояния ----------

def load_chat():
    try:
        value = open(CHAT_FILE, encoding="utf-8").read().strip()
        return int(value) if value else None
    except (OSError, ValueError):
        return None


def save_chat(chat_id):
    os.makedirs(os.path.dirname(CHAT_FILE), exist_ok=True)
    with open(CHAT_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{int(chat_id)}\n")


def forget_chat():
    try:
        os.remove(CHAT_FILE)
    except OSError:
        pass


def last_status():
    try:
        parts = open(STATUS_FILE, encoding="utf-8").read().strip().split(";")
        return (parts + ["", "", ""])[:3]
    except OSError:
        return ["", "", ""]


def finish(state, key="", code=0):
    state = clean(state)
    os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
    with open(STATUS_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{msk_now():%Y.%m.%d %H:%M:%S};{state};{clean(key)}\n")
    print("Telegram:", state)
    sys.exit(code)


# ---------- отчёт ----------

def read_report():
    if not os.path.exists(REPORT):
        return None
    raw = open(REPORT, encoding="utf-8-sig").read().replace("\r", "")
    lines = raw.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or lines[-1].strip() != "#END":
        return {"error": "в файле нет строки #END"}
    lines.pop()
    stamp, photo, body = None, None, []
    for line in lines:
        if not body and stamp is None and line.startswith("#TIME "):
            stamp = line[6:].strip()
        elif not body and photo is None and line.startswith("#PHOTO "):
            photo = os.path.basename(line[7:].strip())
        else:
            body.append(line.rstrip())
    text = "\n".join(body).strip()
    when = None
    if stamp:
        for fmt in ("%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M"):
            try:
                when = dt.datetime.strptime(stamp, fmt)
                break
            except ValueError:
                pass
        if when is None:
            return {"error": "строка #TIME записана неверно"}
    key = stamp or hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    if photo:
        key += "+" + photo
    return {"stamp": stamp, "when": when, "photo": photo, "text": text, "key": key}


def chunks(text, limit=CHUNK):
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = line if not cur else cur + "\n" + line
    if cur.strip():
        parts.append(cur)
    return [p for p in parts if p.strip()]


# ---------- группа ----------

def find_chat():
    """Последняя группа, где бот состоит (или канал, где он администратор).

    Возвращает (id, сколько подходящих чатов видно, что бот вообще видит)."""
    alive = {}
    seen = {"private": set(), "group": set(), "channel": set()}
    updates = call("getUpdates", {"timeout": 0, "limit": 100}) or []

    def note(chat):
        kind = chat.get("type")
        kind = "group" if kind in ("group", "supergroup") else kind
        if kind in seen and chat.get("id") is not None:
            seen[kind].add(chat["id"])
        return kind

    for upd in updates:
        member = upd.get("my_chat_member")
        if member:
            chat = member.get("chat") or {}
            kind = note(chat)
            status = (member.get("new_chat_member") or {}).get("status", "")
            if kind == "group":
                alive.pop(chat["id"], None)
                if status not in ("left", "kicked"):
                    alive[chat["id"]] = "group"
            elif kind == "channel":
                alive.pop(chat["id"], None)
                if status == "administrator":
                    alive[chat["id"]] = "channel"
            continue
        msg = (upd.get("message") or upd.get("edited_message")
               or upd.get("channel_post") or upd.get("edited_channel_post") or {})
        chat = msg.get("chat") or {}
        kind = note(chat)
        if kind == "channel":
            alive.pop(chat["id"], None)
            alive[chat["id"]] = "channel"
            continue
        if kind != "group":
            continue
        cid = chat["id"]
        left = msg.get("left_chat_member") or {}
        if left.get("is_bot") and left.get("id") == BOT.get("id"):
            alive.pop(cid, None)
            continue
        moved = msg.get("migrate_to_chat_id")
        alive.pop(cid, None)
        if moved:
            alive.pop(moved, None)
            alive[moved] = "group"
        else:
            alive[cid] = "group"
    summary = (f"обновлений {len(updates)}, личных чатов {len(seen['private'])}, "
               f"групп {len(seen['group'])}, каналов {len(seen['channel'])}")
    groups = [c for c, kind in alive.items() if kind == "group"]
    channels = [c for c, kind in alive.items() if kind == "channel"]
    pick = groups[-1] if groups else (channels[-1] if channels else None)
    return pick, len(groups) + len(channels), summary


def guarded(action, chat):
    """Выполняет отправку; чинит переезд группы, замечает потерю группы."""
    try:
        return action(chat), chat
    except TgError as err:
        moved = err.params.get("migrate_to_chat_id")
        if moved:
            save_chat(moved)
            return action(moved), moved
        low = err.desc.lower()
        if err.code in (400, 403) and any(s in low for s in LOST):
            forget_chat()
            raise ChatLost(err.desc) from None
        raise


def send_text(chat, text):
    count = 0
    for part in chunks(text):
        if count:
            time.sleep(PAUSE)
        call("sendMessage", {"chat_id": chat, "text": part,
                             "disable_web_page_preview": "true"})
        count += 1
    return count


def send_photo(chat, path):
    with open(path, "rb") as f:
        data = f.read()
    ctype = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png"
    name = "chart.jpg" if ctype == "image/jpeg" else "chart.png"
    call("sendPhoto", {"chat_id": chat}, {"photo": (name, data, ctype)}, timeout=90)
    return 1


BOT = {}


def main():
    report = read_report()
    key = (report or {}).get("key", "")
    if not TOKEN:
        finish("нет токена: добавьте секрет TG_TOKEN в настройках репозитория", key)
    try:
        BOT.update(call("getMe") or {})
    except TgError as err:
        if err.code in (401, 404):
            finish("токен не подошёл: проверьте секрет TG_TOKEN", key, code=1)
        finish(f"Telegram ответил {err.code}: {err.desc}", key, code=1)
    chat, first = load_chat(), False
    try:
        if chat is None:
            chat, seen, summary = find_chat()
            if chat is None:
                tag = hashlib.sha256((BOT.get("username") or "").lower().encode()).hexdigest()[:8]
                finish("жду группу: бот её не видит (бот " + tag + ", " + summary + "). "
                       "Добавьте бота в группу и напишите там /start@имя_бота", key)
            save_chat(chat)
            first = True
            _, chat = guarded(lambda c: send_text(c, GREETING), chat)
            if seen > 1:
                print(f"Telegram: бот состоит в {seen} группах, выбрана последняя")

        note = ", группа найдена" if first else ""
        if report is None:
            finish("подключён, отчёта в папке outbox нет" + note)
        if "error" in report:
            finish("отчёт не отправлен: " + report["error"] + note, "ошибка", code=1)
        if not report["text"] and not report["photo"]:
            finish("отчёт пустой, не отправляю" + note, key)
        if report["when"] and msk_now() - report["when"] > dt.timedelta(hours=MAX_AGE_HOURS):
            finish("отчёт старше 3 часов, не отправляю" + note, key)
        _, old_state, old_key = last_status()
        if old_key == key and old_state.startswith("отправлено"):
            print("Telegram: этот отчёт уже отправлен, повторять не буду")
            sys.exit(0)

        parts = photos = 0
        if report["text"]:
            parts, chat = guarded(lambda c: send_text(c, report["text"]), chat)
        if report["photo"]:
            path = os.path.join(OUTBOX, report["photo"])
            if os.path.exists(path):
                if parts:
                    time.sleep(PAUSE)
                photos, chat = guarded(lambda c: send_photo(c, path), chat)
            else:
                print("Telegram: картинки", report["photo"], "в папке outbox нет")
        finish(f"отправлено: сообщений {parts}, картинок {photos}" + note, key)
    except ChatLost as err:
        finish(f"группа недоступна ({err}): добавьте бота заново и напишите /start@имя_бота",
               key, code=1)
    except TgError as err:
        finish(f"Telegram ответил {err.code}: {err.desc}", key, code=1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as err:  # на всякий случай: без трассировки и без токена
        finish("ошибка скрипта: " + type(err).__name__ + " " + clean(err), code=1)
