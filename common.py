"""Общие настройки и форматирование для бота и веб-панели."""
import csv
import io
import os
import re
from datetime import datetime, timedelta, timezone

from db import ST_CANCELLED, ST_ISSUED, ST_PENDING, ROLE_ADMIN, ROLE_SENDER, ROLE_CASHIER, parse_iso


# ======================= настройки =======================
def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
ADMIN_NAME = os.environ.get("ADMIN_NAME", "НОЗИМ")
LOG_CHANNEL_ID = os.environ.get("LOG_CHANNEL_ID", "").strip()
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "5"))))
DB_PATH = os.environ.get("DB_PATH", "perevod.db")
PAGE = 15

PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
PANEL_HOST = os.environ.get("PANEL_HOST", "127.0.0.1")
PANEL_PORT = int(os.environ.get("PANEL_PORT", "8080"))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "uploads")


# ======================= форматирование =======================
def num(x) -> str:
    x = float(x or 0)
    if abs(x - round(x)) < 1e-9:
        return f"{int(round(x)):,}".replace(",", " ")
    return f"{x:,.2f}".replace(",", " ")


def money(usd, uzs) -> str:
    parts = []
    if usd:
        parts.append(f"${num(usd)}")
    if uzs:
        parts.append(f"{num(uzs)} сум")
    return " + ".join(parts) if parts else "0"


def local(s) -> str:
    if not s:
        return "—"
    return parse_iso(s).astimezone(TZ).strftime("%d.%m.%Y %H:%M")


STATUS = {ST_PENDING: "⏳ Не выдан", ST_ISSUED: "✅ Выдан", ST_CANCELLED: "❌ Отменён"}
STATUS_ICON = {ST_PENDING: "⏳", ST_ISSUED: "✅", ST_CANCELLED: "❌"}
ROLE_NAMES = {ROLE_ADMIN: "Админ", ROLE_SENDER: "Отправитель", ROLE_CASHIER: "Раздатчик"}


def parse_amount(text: str):
    t = text.replace(" ", "").replace(" ", "").replace(",", ".")
    t = t.replace("$", "").lower().replace("сум", "").replace("sum", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return v if v >= 0 else None


def parse_when(text: str):
    """Понимает: 30м, 2ч, 1д, 18:30, 05.12 10:00, 05.12.2026 10:00. Возвращает UTC."""
    t = text.strip().lower().replace(",", " ")
    now = datetime.now(TZ)
    m = re.fullmatch(r"(\d+)\s*(м|мин|ч|час|д|дн|день|дня|дней)", t)
    if m:
        n, u = int(m.group(1)), m.group(2)
        delta = timedelta(minutes=n) if u.startswith("м") else (
            timedelta(hours=n) if u.startswith("ч") else timedelta(days=n))
        return (now + delta).astimezone(timezone.utc)
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", t)
    if m:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt.astimezone(timezone.utc)
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2})[:.](\d{2})", t)
    if m:
        year = int(m.group(3)) if m.group(3) else now.year
        if year < 100:
            year += 2000
        try:
            dt = datetime(year, int(m.group(2)), int(m.group(1)), int(m.group(4)),
                          int(m.group(5)), tzinfo=TZ)
        except ValueError:
            return None
        if not m.group(3) and dt < now:
            dt = dt.replace(year=year + 1)
        return dt.astimezone(timezone.utc)
    return None




def export_csv(db, creator_id=None) -> bytes:
    """Все переводы в CSV для Excel (разделитель «;», UTF-8 с BOM)."""
    rows = db.all_transfers(creator_id)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["№", "Создан", "Создатель", "Отправитель", "Тел. отправителя", "Сумма USD",
                "Сумма сум", "Получатель", "Тел. получателя", "Код", "Статус", "Выдан", "Выдал",
                "Комментарии"])
    for t in rows:
        coms = " | ".join(f"{db.user_name(x['author_id'])}: {x['text']}" for x in db.comments(t["id"]))
        w.writerow([t["id"], local(t["created_at"]), db.user_name(t["creator_id"]), t["sender_name"],
                    t["sender_phone"], num(t["amount_usd"]).replace(" ", ""), t["amount_uzs"],
                    t["recipient_name"], t["recipient_phone"], t["code"],
                    STATUS[t["status"]][2:], local(t["issued_at"]) if t["issued_at"] else "",
                    db.user_name(t["issued_by"]) if t["issued_by"] else "", coms])
    return buf.getvalue().encode("utf-8-sig")
