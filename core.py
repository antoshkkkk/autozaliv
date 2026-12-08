"""Расписание (CSV) и выполнение публикаций."""
import csv
import json
import os
from datetime import datetime

from uploaders import BASE, UPLOADERS

ACCOUNTS_FILE = os.path.join(BASE, "accounts.json")
FIELDS = ["video_path", "title", "description", "account", "publish_at",
          "status", "result"]
TIME_FMT = "%Y-%m-%d %H:%M"
# status: пусто/pending = ждёт, done = опубликовано, error = ошибка


def load_accounts():
    if not os.path.exists(ACCOUNTS_FILE):
        return {}
    with open(ACCOUNTS_FILE, encoding="utf-8") as f:
        return {a["name"]: a for a in json.load(f)["accounts"]}


def load_schedule(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in FIELDS:
            r.setdefault(k, "")
    return rows


def save_schedule(path, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def is_due(row, now=None):
    if row["status"] in ("done", "error"):
        return False
    try:
        t = datetime.strptime(row["publish_at"].strip(), TIME_FMT)
    except ValueError:
        return False
    return t <= (now or datetime.now())


def publish_row(row, accounts, log, dry_run=False):
    """Публикует одну строку. Обновляет row['status'] и row['result']."""
    acc = accounts.get(row["account"])
    try:
        if not acc:
            raise RuntimeError(f"аккаунт «{row['account']}» не найден в accounts.json")
        if not os.path.isfile(row["video_path"]):
            raise RuntimeError(f"файл не найден: {row['video_path']}")
        log(f"Публикую «{row['title']}» → {acc['name']} ({acc['platform']})")
        if dry_run:
            result = "dry-run"
        else:
            result = UPLOADERS[acc["platform"]](
                acc, row["video_path"], row["title"], row["description"], log)
        row["status"], row["result"] = "done", result
        log(f"  OK: {result}")
    except Exception as e:  # ошибка одного видео не должна останавливать остальные
        row["status"], row["result"] = "error", str(e)[:300]
        log(f"  ОШИБКА: {e}")
