"""Telegram-бот для публикации видео (обычный Bot API, нужен только токен BotFather).

Запуск на сервере: python bot.py

Видео до 20 МБ можно прислать прямо в чат. Большие файлы закиньте на сервер
в папку inbox/ (scp / WinSCP) и выберите их командой /files.
Зависимость только requests: никаких api_id и api_hash.
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ.setdefault("AUTOPOSTER_HEADLESS", "1")  # на сервере нет браузера для входа

import requests  # noqa: E402

import core  # noqa: E402
from uploaders import BASE  # noqa: E402

with open(os.path.join(BASE, "bot_config.json"), encoding="utf-8") as f:
    CFG = json.load(f)
TOKEN = CFG["bot_token"]
OWNERS = {int(x) for x in CFG["owner_ids"]}
TZ = ZoneInfo(CFG.get("timezone", "Europe/Moscow"))
SCHEDULE = os.path.join(BASE, "bot_schedule.csv")
VIDEOS = os.path.join(BASE, "videos")   # скачанные из чата
INBOX = os.path.join(BASE, "inbox")     # сюда кладёте большие файлы сами
os.makedirs(VIDEOS, exist_ok=True)
os.makedirs(INBOX, exist_ok=True)
TIME_FMT = core.TIME_FMT
API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"
LIMIT = 20 * 1024 * 1024
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".mkv")

states = {}                       # user_id -> диалог (трогается только из главного потока)
file_lock = threading.Lock()      # защищает bot_schedule.csv
wake = threading.Event()          # будит планировщик сразу после добавления задач

HELP = ("Пришлите видео до 20 МБ, и я спрошу название, описание, аккаунты и время.\n"
        "Большие файлы положите на сервер в папку inbox/ и нажмите /files.\n"
        "/queue список ожидающих публикаций (с кнопками отмены)\n/cancel отменить текущий диалог")


# ------------------------------------------------------------ Bot API
def api(method, **params):
    r = requests.post(f"{API}/{method}", json=params, timeout=60)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", str(data)))
    return data["result"]


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    return api("sendMessage", **p)


def edit(chat_id, message_id, text, kb=None):
    p = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    try:
        api("editMessageText", **p)
    except RuntimeError as e:
        if "not modified" not in str(e):
            raise


def btn(text, data):
    return {"text": text, "callback_data": data}


def download(file_id, dest):
    info = api("getFile", file_id=file_id)
    with requests.get(f"{FILE_API}/{info['file_path']}", stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                f.write(chunk)


# ------------------------------------------------------------ расписание
def now_local():
    return datetime.now(TZ).replace(tzinfo=None)


def parse_time(s):
    s = s.strip()
    for fmt in (TIME_FMT, "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        try:
            t = now_local().replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        except ValueError:
            return None
        return t if t > now_local() else t + timedelta(days=1)
    return None


def read_rows():
    return core.load_schedule(SCHEDULE) if os.path.exists(SCHEDULE) else []


def add_rows(new_rows):
    with file_lock:
        rows = read_rows()
        rows.extend(new_rows)
        core.save_schedule(SCHEDULE, rows)


def row_id(r):
    raw = "|".join([r["video_path"], r["account"], r["publish_at"], r["title"]])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]


def delete_row(rid):
    """Удаляет ожидающую публикацию. Возвращает её или None."""
    with file_lock:
        rows = read_rows()
        for r in rows:
            if r["status"] not in ("done", "error") and row_id(r) == rid:
                rows.remove(r)
                core.save_schedule(SCHEDULE, rows)
                # временный файл удаляем, если на него больше нет публикаций
                if os.path.dirname(os.path.abspath(r["video_path"])) == os.path.abspath(VIDEOS) \
                        and not any(x["video_path"] == r["video_path"] for x in rows):
                    try:
                        os.remove(r["video_path"])
                    except OSError:
                        pass
                return r
    return None


def run_due():
    """Публикует всё, что пора. Возвращает тексты уведомлений."""
    with file_lock:
        due = [dict(r) for r in read_rows() if core.is_due(r, now_local())]
    if not due:
        return []
    accounts = core.load_accounts()
    notes = []
    for row in due:
        core.publish_row(row, accounts, print, False)  # сеть вне блокировки
        with file_lock:
            rows = read_rows()
            key = (row["video_path"], row["account"], row["publish_at"], row["title"])
            for r in rows:
                if (r["video_path"], r["account"], r["publish_at"], r["title"]) == key \
                        and r["status"] not in ("done", "error"):
                    r["status"], r["result"] = row["status"], row["result"]
                    break
            core.save_schedule(SCHEDULE, rows)
            same = [r for r in rows if r["video_path"] == row["video_path"]]
            if same and all(r["status"] == "done" for r in same):
                try:
                    os.remove(row["video_path"])  # всё опубликовано, файл больше не нужен
                except OSError:
                    pass
        icon = "✅" if row["status"] == "done" else "❌"
        notes.append(f"{icon} «{row['title']}» → {row['account']}: {row['result']}")
    return notes


def scheduler():
    while True:
        try:
            for n in run_due():
                for uid in OWNERS:
                    try:
                        send(uid, n)
                    except Exception as e:
                        print("notify error:", e)
        except Exception as e:
            print("scheduler error:", e)
        wake.wait(15)
        wake.clear()


# ------------------------------------------------------------ диалог
def accounts_kb(st, names):
    rows = [[btn(("✅ " if n in st["accounts"] else "⬜ ") + n, f"acc:{i}")]
            for i, n in enumerate(names)]
    rows.append([btn("Дальше ▶", "accdone"), btn("Отмена", "cancel")])
    return rows


def drop_state(uid):
    st = states.pop(uid, None)
    if st and st.get("temp") and st.get("path"):  # файлы из inbox не трогаем
        try:
            os.remove(st["path"])
        except OSError:
            pass


def list_inbox():
    files = [n for n in sorted(os.listdir(INBOX)) if n.lower().endswith(VIDEO_EXT)]
    return files[:20]


def finish(chat_id, uid, when):
    st = states.pop(uid)
    new = [{"video_path": st["path"], "title": st["title"], "description": st["desc"],
            "account": a, "publish_at": when.strftime(TIME_FMT), "status": "", "result": ""}
           for a in sorted(st["accounts"])]
    add_rows(new)
    send(chat_id, f"Запланировано публикаций: {len(new)} на {when.strftime(TIME_FMT)} ({TZ.key}).")
    wake.set()


def start_dialog(uid, chat_id, path, temp):
    drop_state(uid)
    states[uid] = {"step": "title", "path": path, "temp": temp, "accounts": set()}
    send(chat_id, "Видео получено. Пришлите название.")


def on_message(m):
    uid, chat_id = m["from"]["id"], m["chat"]["id"]
    text = (m.get("text") or "").strip()
    if uid not in OWNERS:
        if text == "/start":  # помогает узнать свой ID для bot_config.json
            send(chat_id, f"Доступ закрыт. Ваш Telegram ID: {uid}")
        return
    if text in ("/start", "/help"):
        send(chat_id, HELP)
        return
    if text == "/cancel":
        drop_state(uid)
        send(chat_id, "Отменено.")
        return
    if text == "/queue":
        with file_lock:
            rows = [r for r in read_rows() if r["status"] not in ("done", "error")]
        if not rows:
            send(chat_id, "Очередь пуста.")
        else:
            rows = rows[:30]
            send(chat_id, "Ожидают (нажмите на строку, чтобы отменить):\n" + "\n".join(
                f"{i}. {r['publish_at']}  {r['account']}  {r['title']}"
                for i, r in enumerate(rows, 1)),
                [[btn(f"❌ {i}. {r['title'][:30]} → {r['account']}", "qdel:" + row_id(r))]
                 for i, r in enumerate(rows, 1)])
        return
    if text == "/files":
        files = list_inbox()
        if not files:
            send(chat_id, "Папка inbox/ на сервере пуста.")
            return
        drop_state(uid)
        states[uid] = {"step": "pick", "files": files, "accounts": set()}
        kb = [[btn(n[:50], f"file:{i}")] for i, n in enumerate(files)]
        kb.append([btn("Отмена", "cancel")])
        send(chat_id, "Выберите файл из inbox/:", kb)
        return

    video = m.get("video")
    doc = m.get("document")
    if not video and doc and (doc.get("mime_type") or "").startswith("video/"):
        video = doc
    if video:
        if not core.load_accounts():
            send(chat_id, "На сервере пуст accounts.json.")
            return
        if (video.get("file_size") or 0) > LIMIT:
            send(chat_id, "Файл больше 20 МБ, Telegram не отдаёт такие боту. "
                          "Загрузите его на сервер в папку inbox/ (scp или WinSCP) "
                          "и нажмите /files.")
            return
        send(chat_id, "Скачиваю видео...")
        ext = os.path.splitext(video.get("file_name") or "")[1].lower()
        if ext not in VIDEO_EXT:
            ext = ".mp4"
        path = os.path.join(VIDEOS, f"{int(time.time())}_{m['message_id']}{ext}")
        try:
            download(video["file_id"], path)
        except Exception as e:
            send(chat_id, f"Не удалось скачать: {e}")
            return
        start_dialog(uid, chat_id, path, temp=True)
        return

    st = states.get(uid)
    if not st or not text:
        return
    if st["step"] == "title":
        st["title"], st["step"] = text, "desc"
        send(chat_id, "Пришлите описание (или «-», чтобы оставить пустым).")
    elif st["step"] == "desc":
        st["desc"] = "" if text == "-" else text
        st["step"] = "accounts"
        send(chat_id, "Выберите аккаунты:", accounts_kb(st, list(core.load_accounts())))
    elif st["step"] == "time":
        when = parse_time(text)
        if not when:
            send(chat_id, "Не понял время. Формат: 2026-12-10 18:00 или просто 18:00")
            return
        finish(chat_id, uid, when)


def on_callback(cb):
    uid = cb["from"]["id"]
    chat_id, mid = cb["message"]["chat"]["id"], cb["message"]["message_id"]
    if uid not in OWNERS:
        return
    data = cb.get("data", "")
    st = states.get(uid)

    def answer(text=None, alert=False):
        api("answerCallbackQuery", callback_query_id=cb["id"], text=text or "", show_alert=alert)

    if data.startswith("qdel:"):
        r = delete_row(data[5:])
        answer()
        edit(chat_id, mid, f"Отменено: «{r['title']}» → {r['account']}. Обновите список: /queue"
             if r else "Эта публикация уже выполнена или отменена. Обновите список: /queue")
        return
    if not st:
        answer("Диалог устарел, начните заново.", True)
        return
    names = list(core.load_accounts())
    answer()
    if data == "cancel":
        drop_state(uid)
        edit(chat_id, mid, "Отменено.")
    elif data.startswith("file:") and st["step"] == "pick":
        i = int(data[5:])
        if i >= len(st["files"]) or not names:
            edit(chat_id, mid, "Файл или аккаунты не найдены.")
            return
        path = os.path.join(INBOX, st["files"][i])
        if not os.path.isfile(path):
            edit(chat_id, mid, "Файл уже удалён с сервера.")
            return
        states.pop(uid)
        states[uid] = {"step": "title", "path": path, "temp": False, "accounts": set()}
        edit(chat_id, mid, f"Выбран {st['files'][i]}. Пришлите название.")
    elif data.startswith("acc:") and st["step"] == "accounts":
        st["accounts"] ^= {names[int(data[4:])]}
        edit(chat_id, mid, "Выберите аккаунты:", accounts_kb(st, names))
    elif data == "accdone" and st["step"] == "accounts":
        if not st["accounts"]:
            answer("Выберите хотя бы один аккаунт.", True)
            return
        st["step"] = "when"
        edit(chat_id, mid, "Когда публиковать?", [
            [btn("Сейчас", "when:now"), btn("Через час", "when:1h")],
            [btn("Ввести время", "when:custom"), btn("Отмена", "cancel")]])
    elif data == "when:now" and st["step"] == "when":
        edit(chat_id, mid, "Принято.")
        finish(chat_id, uid, now_local())
    elif data == "when:1h" and st["step"] == "when":
        edit(chat_id, mid, "Принято.")
        finish(chat_id, uid, now_local() + timedelta(hours=1))
    elif data == "when:custom" and st["step"] == "when":
        st["step"] = "time"
        edit(chat_id, mid, f"Пришлите время ({TZ.key}): 2026-12-10 18:00 или просто 18:00")


def handle(update):
    if "message" in update:
        on_message(update["message"])
    elif "callback_query" in update:
        on_callback(update["callback_query"])


def main():
    threading.Thread(target=scheduler, daemon=True).start()
    print("Бот запущен")
    offset = None
    while True:
        try:
            params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            r = requests.post(f"{API}/getUpdates", json=params, timeout=45).json()
            if not r.get("ok"):
                raise RuntimeError(r.get("description"))
            for u in r["result"]:
                offset = u["update_id"] + 1
                try:
                    handle(u)
                except Exception as e:  # ошибка одного сообщения не должна ронять бота
                    print("handler error:", e)
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
