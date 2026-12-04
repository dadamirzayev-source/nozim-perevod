"""База данных бота переводов (SQLite). Без внешних зависимостей."""
import random
import sqlite3
from datetime import datetime, timedelta, timezone

ROLE_ADMIN = "admin"
ROLE_SENDER = "sender"
ROLE_CASHIER = "cashier"

ST_PENDING = "pending"
ST_ISSUED = "issued"
ST_CANCELLED = "cancelled"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    creator_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL,
    sender_phone TEXT NOT NULL,
    check_file_id TEXT,
    amount_usd REAL NOT NULL DEFAULT 0,
    amount_uzs INTEGER NOT NULL DEFAULT 0,
    recipient_name TEXT NOT NULL,
    recipient_phone TEXT NOT NULL,
    code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    issued_at TEXT,
    issued_by INTEGER
);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    remind_at TEXT NOT NULL,
    text TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cash_ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    currency TEXT NOT NULL,
    amount REAL NOT NULL,
    transfer_id INTEGER,
    user_id INTEGER NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    transfer_id INTEGER,
    details TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cash_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,            -- deposit (приход в кассу) / withdraw (расход из кассы)
    currency TEXT NOT NULL,
    amount REAL NOT NULL,
    note TEXT,
    created_by INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending / confirmed / rejected / cancelled
    decided_by INTEGER,
    decided_at TEXT,
    decide_note TEXT
);
CREATE TABLE IF NOT EXISTS sender_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    sender_id INTEGER NOT NULL,     -- какой отправитель отдал деньги НОЗИМу
    currency TEXT NOT NULL,
    amount REAL NOT NULL,
    note TEXT,
    created_by INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending / confirmed / rejected / cancelled
    decided_by INTEGER,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS ix_tr_status ON transfers(status);
CREATE INDEX IF NOT EXISTS ix_tr_creator ON transfers(creator_id);
"""

EDITABLE_FIELDS = {
    "sender_name": "Имя отправителя",
    "sender_phone": "Телефон отправителя",
    "recipient_name": "Имя получателя",
    "recipient_phone": "Телефон получателя",
    "amount_usd": "Сумма USD",
    "amount_uzs": "Сумма в сумах",
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        for col in ("check_hash TEXT", "check_result TEXT", "received_by INTEGER", "received_at TEXT"):
            try:
                self.conn.execute(f"ALTER TABLE transfers ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        for col in ("pin_hash TEXT", "unlocked_until TEXT", "pin_fails INTEGER NOT NULL DEFAULT 0",
                    "device TEXT", "approved INTEGER NOT NULL DEFAULT 1", "ip TEXT",
                    "bio_cred_id TEXT", "bio_pubkey TEXT", "bio_counter INTEGER NOT NULL DEFAULT 0"):
            try:
                self.conn.execute(f"ALTER TABLE sessions ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass  # колонка уже есть
        self.conn.commit()

    # ---------- пользователи ----------
    def upsert_user(self, tg_id: int, name: str, role: str):
        self.conn.execute(
            "INSERT INTO users(tg_id, name, role, active) VALUES(?,?,?,1) "
            "ON CONFLICT(tg_id) DO UPDATE SET name=excluded.name, role=excluded.role, active=1",
            (tg_id, name, role),
        )
        self.conn.commit()

    def deactivate_user(self, tg_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE users SET active=0 WHERE tg_id=? AND role!=?", (tg_id, ROLE_ADMIN)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_user(self, tg_id: int):
        return self.conn.execute(
            "SELECT * FROM users WHERE tg_id=? AND active=1", (tg_id,)
        ).fetchone()

    def user_name(self, tg_id) -> str:
        if tg_id is None:
            return "—"
        r = self.conn.execute("SELECT name FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        return r["name"] if r else str(tg_id)

    def users(self, role=None, active_only=True):
        q = "SELECT * FROM users WHERE 1=1"
        args = []
        if active_only:
            q += " AND active=1"
        if role:
            q += " AND role=?"
            args.append(role)
        return self.conn.execute(q + " ORDER BY role, name", args).fetchall()

    def creators(self):
        """Все, кто может создавать переводы (НОЗИМ, отправители, раздатчики), включая бывших."""
        return self.conn.execute(
            "SELECT * FROM users WHERE role IN (?,?,?) ORDER BY role, name",
            (ROLE_ADMIN, ROLE_SENDER, ROLE_CASHIER),
        ).fetchall()

    def migrate_user_id(self, old_id: int, new_id: int):
        """Перенос всей истории со старого Telegram ID на новый (НОЗИМ сменил аккаунт).
        Старый аккаунт после этого не имеет доступа."""
        if old_id == new_id:
            return
        cols = [("transfers", "creator_id"), ("transfers", "issued_by"), ("transfers", "received_by"),
                ("comments", "author_id"), ("reminders", "user_id"), ("cash_ops", "user_id"),
                ("audit", "user_id"), ("cash_requests", "created_by"), ("cash_requests", "decided_by"),
                ("sender_payments", "created_by"), ("sender_payments", "decided_by"),
                ("sender_payments", "sender_id")]
        old_user = self.conn.execute("SELECT * FROM users WHERE tg_id=?", (old_id,)).fetchone()
        for table, col in cols:
            self.conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (new_id, old_id))
        if old_user:
            self.conn.execute("DELETE FROM users WHERE tg_id=?", (new_id,))
            self.conn.execute("UPDATE users SET tg_id=? WHERE tg_id=?", (new_id, old_id))
        self.conn.commit()
        self.log(new_id, "migrate_id", None, f"Telegram ID {old_id} → {new_id}: история перенесена, старый ID без доступа")

    # ---------- журнал ----------
    def log(self, user_id: int, action: str, transfer_id=None, details: str = ""):
        self.conn.execute(
            "INSERT INTO audit(created_at,user_id,action,transfer_id,details) VALUES(?,?,?,?,?)",
            (iso(now_utc()), user_id, action, transfer_id, details),
        )
        self.conn.commit()

    def audit_for(self, transfer_id: int):
        return self.conn.execute(
            "SELECT * FROM audit WHERE transfer_id=? ORDER BY id", (transfer_id,)
        ).fetchall()

    # ---------- переводы ----------
    def _new_code(self) -> str:
        used = {
            r["code"]
            for r in self.conn.execute(
                "SELECT code FROM transfers WHERE status=?", (ST_PENDING,)
            )
        }
        for _ in range(1000):
            c = f"{random.randint(0, 9999):04d}"
            if c not in used:
                return c
        return f"{random.randint(0, 9999):04d}"

    def create_transfer(self, creator_id, sender_name, sender_phone, check_file_id,
                        amount_usd, amount_uzs, recipient_name, recipient_phone,
                        check_result=None) -> int:
        """Создаётся только после того, как создатель подтвердил: деньги поступили."""
        import json as _json
        code = self._new_code()
        cr = check_result or {}
        cur = self.conn.execute(
            "INSERT INTO transfers(created_at,creator_id,sender_name,sender_phone,check_file_id,"
            "amount_usd,amount_uzs,recipient_name,recipient_phone,code,status,"
            "check_hash,check_result,received_by,received_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (iso(now_utc()), creator_id, sender_name, sender_phone, check_file_id,
             float(amount_usd), int(amount_uzs), recipient_name, recipient_phone, code, ST_PENDING,
             cr.get("info", {}).get("hash"), _json.dumps(cr, ensure_ascii=False) if cr else None,
             creator_id, iso(now_utc())),
        )
        self.conn.commit()
        tid = cur.lastrowid
        verdict = {"suspicious": " ⚠️ чек подозрительный", "attention": " (у чека замечания)"}.get(
            cr.get("verdict"), "")
        self.log(creator_id, "create", tid,
                 f"USD {amount_usd}, сум {amount_uzs}, получатель {recipient_name}; "
                 f"поступление денег подтверждено{verdict}")
        return tid

    def check_hashes(self, exclude_tid=None):
        return [(r["id"], r["check_hash"]) for r in self.conn.execute(
            "SELECT id, check_hash FROM transfers WHERE check_hash IS NOT NULL AND id != ?",
            (exclude_tid or 0,))]

    def find_op_no(self, op_no, exclude_tid=None):
        r = self.conn.execute(
            "SELECT id FROM transfers WHERE check_result LIKE ? AND id != ? ORDER BY id LIMIT 1",
            (f'%"op_no": "{op_no}"%', exclude_tid or 0)).fetchone()
        return r["id"] if r else None

    def check_result(self, t):
        import json as _json
        try:
            return _json.loads(t["check_result"]) if t["check_result"] else None
        except (ValueError, TypeError):
            return None

    def set_check_result(self, tid, cr):
        import json as _json
        self.conn.execute("UPDATE transfers SET check_hash=?, check_result=? WHERE id=?",
                          (cr.get("info", {}).get("hash"), _json.dumps(cr, ensure_ascii=False), tid))
        self.conn.commit()

    def get_transfer(self, tid: int):
        return self.conn.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()

    def list_transfers(self, status=None, creator_id=None, limit=20, offset=0, oldest_first=False):
        q = "SELECT * FROM transfers WHERE 1=1"
        args = []
        if status:
            q += " AND status=?"
            args.append(status)
        if creator_id:
            q += " AND creator_id=?"
            args.append(creator_id)
        q += f" ORDER BY id {'ASC' if oldest_first else 'DESC'} LIMIT ? OFFSET ?"
        args += [limit, offset]
        return self.conn.execute(q, args).fetchall()

    def count_transfers(self, status=None, creator_id=None) -> int:
        q = "SELECT COUNT(*) c FROM transfers WHERE 1=1"
        args = []
        if status:
            q += " AND status=?"
            args.append(status)
        if creator_id:
            q += " AND creator_id=?"
            args.append(creator_id)
        return self.conn.execute(q, args).fetchone()["c"]

    def search(self, text: str, creator_id=None, limit=20):
        t = text.strip()
        digits = "".join(ch for ch in t if ch.isdigit())
        conds, args = [], []
        if t.lstrip("№#").isdigit():
            conds.append("id=?")
            args.append(int(t.lstrip("№#")))
        if len(digits) == 4:
            conds.append("code=?")
            args.append(digits)
        if len(digits) >= 4:
            conds.append("REPLACE(REPLACE(REPLACE(recipient_phone,' ',''),'-',''),'+','') LIKE ?")
            args.append(f"%{digits}%")
            conds.append("REPLACE(REPLACE(REPLACE(sender_phone,' ',''),'-',''),'+','') LIKE ?")
            args.append(f"%{digits}%")
        conds.append("recipient_name LIKE ?")
        args.append(f"%{t}%")
        conds.append("sender_name LIKE ?")
        args.append(f"%{t}%")
        q = "SELECT * FROM transfers WHERE (" + " OR ".join(conds) + ")"
        if creator_id:
            q += " AND creator_id=?"
            args.append(creator_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return self.conn.execute(q, args).fetchall()

    def update_field(self, tid: int, field: str, value, user_id: int):
        if field not in EDITABLE_FIELDS and field not in ("check_file_id",):
            raise ValueError("Недопустимое поле")
        t = self.get_transfer(tid)
        if t["status"] == ST_ISSUED:
            raise ValueError("Перевод уже выдан — изменять его нельзя.")
        old = t[field]
        self.conn.execute(f"UPDATE transfers SET {field}=? WHERE id=?", (value, tid))
        self.conn.commit()
        shown_old = "фото" if field == "check_file_id" else old
        shown_new = "новое фото" if field == "check_file_id" else value
        self.log(user_id, "edit", tid, f"{EDITABLE_FIELDS.get(field, 'Чек')}: {shown_old} → {shown_new}")

    def regenerate_code(self, tid: int, user_id: int) -> str:
        t = self.get_transfer(tid)
        if not t or t["status"] != ST_PENDING:
            raise ValueError("Код можно менять только у невыданного перевода.")
        code = self._new_code()
        self.conn.execute("UPDATE transfers SET code=? WHERE id=?", (code, tid))
        self.conn.commit()
        self.log(user_id, "new_code", tid, "Сгенерирован новый код")
        return code

    # ---------- касса ----------
    def balance(self) -> dict:
        res = {"USD": 0.0, "UZS": 0.0}
        for r in self.conn.execute(
            "SELECT currency, COALESCE(SUM(amount),0) s FROM cash_ops GROUP BY currency"
        ):
            res[r["currency"]] = r["s"]
        return res

    def cash_op(self, kind: str, currency: str, amount: float, user_id: int,
                note: str = "", transfer_id=None, commit=True):
        self.conn.execute(
            "INSERT INTO cash_ops(created_at,kind,currency,amount,transfer_id,user_id,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (iso(now_utc()), kind, currency, amount, transfer_id, user_id, note),
        )
        if commit:
            self.conn.commit()

    def deposit(self, currency, amount, user_id, note=""):
        self.cash_op("deposit", currency, abs(amount), user_id, note)
        self.log(user_id, "deposit", None, f"+{amount} {currency} {note}")

    def withdraw(self, currency, amount, user_id, note=""):
        self.cash_op("withdraw", currency, -abs(amount), user_id, note)
        self.log(user_id, "withdraw", None, f"-{amount} {currency} {note}")

    # ---------- приход/расход кассы с подтверждением второй стороны ----------
    # НОЗИМ записал → подтверждает раздатчик; раздатчик записал → подтверждает НОЗИМ.
    def create_cash_request(self, kind, currency, amount, user_id, note=""):
        if kind not in ("deposit", "withdraw") or currency not in ("USD", "UZS") or amount <= 0:
            raise ValueError("Неверная операция кассы")
        cur = self.conn.execute(
            "INSERT INTO cash_requests(created_at,kind,currency,amount,note,created_by) VALUES(?,?,?,?,?,?)",
            (iso(now_utc()), kind, currency, float(amount), note, user_id))
        self.conn.commit()
        rid = cur.lastrowid
        self.log(user_id, "cash_request", None,
                 f"#{rid} {'приход' if kind == 'deposit' else 'расход'} {amount} {currency} {note}".strip())
        return rid

    def get_cash_request(self, rid):
        return self.conn.execute("SELECT * FROM cash_requests WHERE id=?", (rid,)).fetchone()

    def cash_requests(self, status="pending", limit=50):
        return self.conn.execute("SELECT * FROM cash_requests WHERE status=? ORDER BY id DESC LIMIT ?",
                                 (status, limit)).fetchall()

    def pending_cash(self) -> dict:
        res = {"USD": 0.0, "UZS": 0.0, "n": 0}
        for r in self.cash_requests("pending", 1000):
            res[r["currency"]] += r["amount"] if r["kind"] == "deposit" else -r["amount"]
            res["n"] += 1
        return res

    def can_decide(self, req, user) -> bool:
        """Подтверждает только ВТОРАЯ сторона."""
        if not req or not user or req["status"] != "pending" or req["created_by"] == user["tg_id"]:
            return False
        creator = self.conn.execute("SELECT role FROM users WHERE tg_id=?", (req["created_by"],)).fetchone()
        crole = creator["role"] if creator else None
        if crole == ROLE_ADMIN:
            return user["role"] == ROLE_CASHIER
        if crole == ROLE_CASHIER:
            return user["role"] == ROLE_ADMIN
        return False

    def decide_cash_request(self, rid, user, approve: bool, note=""):
        req = self.get_cash_request(rid)
        if not self.can_decide(req, user):
            return False, "Подтвердить может только вторая сторона, и только пока запись ожидает."
        status = "confirmed" if approve else "rejected"
        self.conn.execute("UPDATE cash_requests SET status=?, decided_by=?, decided_at=?, decide_note=? WHERE id=?",
                          (status, user["tg_id"], iso(now_utc()), note, rid))
        if approve:
            sign = 1 if req["kind"] == "deposit" else -1
            who = self.user_name(req["created_by"])
            self.cash_op(req["kind"], req["currency"], sign * req["amount"], req["created_by"],
                         f"{req['note'] or ''} · записал {who}, подтвердил {user['name']} (#{rid})".strip(" ·"),
                         commit=False)
        self.conn.commit()
        self.log(user["tg_id"], "cash_confirm" if approve else "cash_reject", None,
                 f"#{rid} {req['amount']} {req['currency']}" + (f" ({note})" if note else ""))
        return True, ""

    def cancel_cash_request(self, rid, user):
        req = self.get_cash_request(rid)
        if not req or req["status"] != "pending" or req["created_by"] != user["tg_id"]:
            return False
        self.conn.execute("UPDATE cash_requests SET status='cancelled', decided_by=?, decided_at=? WHERE id=?",
                          (user["tg_id"], iso(now_utc()), rid))
        self.conn.commit()
        self.log(user["tg_id"], "cash_cancel", None, f"#{rid}")
        return True

    # ---------- расчёты отправителей с НОЗИМом ----------
    # Отправитель записывает «отдал НОЗИМу» → подтверждает только НОЗИМ.
    def create_payment(self, sender_id, currency, amount, user_id, note=""):
        if currency not in ("USD", "UZS") or amount <= 0:
            raise ValueError("Неверная сумма")
        cur = self.conn.execute(
            "INSERT INTO sender_payments(created_at,sender_id,currency,amount,note,created_by) VALUES(?,?,?,?,?,?)",
            (iso(now_utc()), sender_id, currency, float(amount), note, user_id))
        self.conn.commit()
        self.log(user_id, "payment", None, f"#{cur.lastrowid} {self.user_name(sender_id)} → НОЗИМ {amount} {currency}")
        return cur.lastrowid

    def get_payment(self, pid):
        return self.conn.execute("SELECT * FROM sender_payments WHERE id=?", (pid,)).fetchone()

    def payments(self, sender_id=None, status=None, limit=50):
        q, a = "SELECT * FROM sender_payments WHERE 1=1", []
        if sender_id:
            q += " AND sender_id=?"
            a.append(sender_id)
        if status:
            q += " AND status=?"
            a.append(status)
        return self.conn.execute(q + " ORDER BY id DESC LIMIT ?", a + [limit]).fetchall()

    def can_decide_payment(self, p, user) -> bool:
        """Отправитель записывает «отдал», подтверждает только НОЗИМ."""
        return bool(p and user and p["status"] == "pending" and user["role"] == ROLE_ADMIN
                    and p["created_by"] != user["tg_id"])

    def decide_payment(self, pid, user, approve: bool):
        p = self.get_payment(pid)
        if not self.can_decide_payment(p, user):
            return False, "Подтвердить может только вторая сторона, и только пока запись ожидает."
        self.conn.execute("UPDATE sender_payments SET status=?, decided_by=?, decided_at=? WHERE id=?",
                          ("confirmed" if approve else "rejected", user["tg_id"], iso(now_utc()), pid))
        self.conn.commit()
        self.log(user["tg_id"], "payment_confirm" if approve else "payment_reject", None,
                 f"#{pid} {p['amount']} {p['currency']}")
        return True, ""

    def cancel_payment(self, pid, user):
        p = self.get_payment(pid)
        if not p or p["status"] != "pending" or p["created_by"] != user["tg_id"]:
            return False
        self.conn.execute("UPDATE sender_payments SET status='cancelled', decided_by=?, decided_at=? WHERE id=?",
                          (user["tg_id"], iso(now_utc()), pid))
        self.conn.commit()
        return True

    def settlement(self, sender_id, since_utc=None) -> dict:
        """Расчёт отправителя с НОЗИМом.
        Долг = сумма СОЗДАННЫХ им переводов (кроме отменённых) − деньги, отданные НОЗИМу и подтверждённые им."""
        created_all = self.stats(None, sender_id)["created"]
        created_per = self.stats(since_utc, sender_id)["created"]
        paid = {"USD": 0.0, "UZS": 0.0}
        wait = {"USD": 0.0, "UZS": 0.0, "n": 0}
        for p in self.conn.execute("SELECT * FROM sender_payments WHERE sender_id=? AND status IN ('confirmed','pending')",
                                   (sender_id,)):
            if p["status"] == "confirmed":
                paid[p["currency"]] += p["amount"]
            else:
                wait[p["currency"]] += p["amount"]
                wait["n"] += 1
        paid_per = {"USD": 0.0, "UZS": 0.0}
        q = "SELECT currency, SUM(amount) s FROM sender_payments WHERE sender_id=? AND status='confirmed'"
        a = [sender_id]
        if since_utc:
            q += " AND decided_at>=?"
            a.append(iso(since_utc))
        for r in self.conn.execute(q + " GROUP BY currency", a):
            paid_per[r["currency"]] = r["s"] or 0
        debt = {"USD": created_all["usd"] - paid["USD"], "UZS": created_all["uzs"] - paid["UZS"]}
        return {"created_total": created_all, "created_period": created_per, "paid_total": paid,
                "paid_period": paid_per, "waiting": wait, "debt": debt}

    def cash_history(self, limit=30):
        return self.conn.execute(
            "SELECT * FROM cash_ops ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def issue(self, tid: int, user_id: int, from_cash: bool = True):
        """Выдать перевод.
        from_cash=True  — выдаёт раздатчик: сумма списывается из кассы (если хватает).
        from_cash=False — выдаёт НОЗИМ сам: перевод отмечается выданным, касса не меняется."""
        t = self.get_transfer(tid)
        if not t:
            return False, "Перевод не найден."
        if t["status"] != ST_PENDING:
            return False, "Этот перевод уже не в статусе «не выдан»."
        if from_cash:
            bal = self.balance()
            short = []
            if t["amount_usd"] > bal["USD"] + 1e-9:
                short.append(f"USD: нужно {t['amount_usd']:g}, в кассе {bal['USD']:g}")
            if t["amount_uzs"] > bal["UZS"] + 1e-9:
                short.append(f"сум: нужно {t['amount_uzs']:g}, в кассе {bal['UZS']:g}")
            if short:
                return False, "В кассе не хватает денег.\n" + "\n".join(short)
            if t["amount_usd"]:
                self.cash_op("issue", "USD", -t["amount_usd"], user_id, "", tid, commit=False)
            if t["amount_uzs"]:
                self.cash_op("issue", "UZS", -t["amount_uzs"], user_id, "", tid, commit=False)
        self.conn.execute(
            "UPDATE transfers SET status=?, issued_at=?, issued_by=? WHERE id=?",
            (ST_ISSUED, iso(now_utc()), user_id, tid),
        )
        self.conn.commit()
        self.log(user_id, "issue", tid, "Выдан из кассы" if from_cash else "Выдан лично (касса не менялась)")
        return True, ""

    def issued_from_cash(self, tid: int) -> bool:
        r = self.conn.execute(
            "SELECT COUNT(*) c FROM cash_ops WHERE transfer_id=? AND kind='issue'", (tid,)).fetchone()
        return r["c"] > 0

    def undo_issue(self, tid: int, user_id: int):
        """Отмена выдачи запрещена: выданный перевод окончательный."""
        return False

    def cancel(self, tid: int, user_id: int):
        t = self.get_transfer(tid)
        if not t or t["status"] != ST_PENDING:
            return False
        self.conn.execute("UPDATE transfers SET status=? WHERE id=?", (ST_CANCELLED, tid))
        self.conn.commit()
        self.log(user_id, "cancel", tid, "Перевод отменён")
        return True

    def restore(self, tid: int, user_id: int):
        t = self.get_transfer(tid)
        if not t or t["status"] != ST_CANCELLED:
            return False
        self.conn.execute("UPDATE transfers SET status=? WHERE id=?", (ST_PENDING, tid))
        self.conn.commit()
        self.log(user_id, "restore", tid, "Перевод восстановлен")
        return True

    def delete(self, tid: int, user_id: int):
        t = self.get_transfer(tid)
        if not t or t["status"] == ST_ISSUED:
            return False
        self.conn.execute("DELETE FROM comments WHERE transfer_id=?", (tid,))
        self.conn.execute("DELETE FROM reminders WHERE transfer_id=?", (tid,))
        self.conn.execute("DELETE FROM transfers WHERE id=?", (tid,))
        self.conn.commit()
        self.log(user_id, "delete", tid,
                 f"Удалён: {t['sender_name']} → {t['recipient_name']}, USD {t['amount_usd']}, сум {t['amount_uzs']}")
        return True

    # ---------- комментарии и напоминания ----------
    def add_comment(self, tid, user_id, text):
        self.conn.execute(
            "INSERT INTO comments(transfer_id,author_id,text,created_at) VALUES(?,?,?,?)",
            (tid, user_id, text, iso(now_utc())),
        )
        self.conn.commit()
        self.log(user_id, "comment", tid, text[:200])

    def comments(self, tid):
        return self.conn.execute(
            "SELECT * FROM comments WHERE transfer_id=? ORDER BY id", (tid,)
        ).fetchall()

    def comment_count(self, tid) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) c FROM comments WHERE transfer_id=?", (tid,)
        ).fetchone()["c"]

    def add_reminder(self, tid, user_id, when_utc: datetime, text):
        self.conn.execute(
            "INSERT INTO reminders(transfer_id,user_id,remind_at,text) VALUES(?,?,?,?)",
            (tid, user_id, iso(when_utc), text),
        )
        self.conn.commit()
        self.log(user_id, "reminder", tid, f"{iso(when_utc)} UTC: {text[:150]}")

    def due_reminders(self):
        return self.conn.execute(
            "SELECT * FROM reminders WHERE sent=0 AND remind_at<=?", (iso(now_utc()),)
        ).fetchall()

    def mark_reminder_sent(self, rid):
        self.conn.execute("UPDATE reminders SET sent=1 WHERE id=?", (rid,))
        self.conn.commit()

    def reminders_for(self, tid):
        return self.conn.execute(
            "SELECT * FROM reminders WHERE transfer_id=? AND sent=0 ORDER BY remind_at", (tid,)
        ).fetchall()

    # ---------- сессии веб-панели (вход по паролю + PIN) ----------
    def new_session(self, days=30, device="", ip="", approved=False) -> str:
        """Новое устройство. Пока НОЗИМ не подтвердит вход в Telegram — approved=0, доступа нет."""
        import secrets
        token = secrets.token_urlsafe(32)
        self.conn.execute(
            "INSERT INTO sessions(token,created_at,expires_at,device,ip,approved) VALUES(?,?,?,?,?,?)",
            (token, iso(now_utc()), iso(now_utc() + timedelta(days=days)), device[:200], ip[:60], int(approved)))
        self.conn.commit()
        return token

    def session_by_id(self, sid):
        return self.conn.execute("SELECT rowid AS sid, * FROM sessions WHERE rowid=?", (sid,)).fetchone()

    def session_id(self, token):
        r = self.conn.execute("SELECT rowid FROM sessions WHERE token=?", (token,)).fetchone()
        return r[0] if r else None

    def approve_session(self, sid) -> bool:
        cur = self.conn.execute("UPDATE sessions SET approved=1 WHERE rowid=? AND approved=0", (sid,))
        self.conn.commit()
        return cur.rowcount > 0

    def drop_session_id(self, sid):
        self.conn.execute("DELETE FROM sessions WHERE rowid=?", (sid,))
        self.conn.commit()

    def sessions_list(self):
        return self.conn.execute("SELECT rowid AS sid, * FROM sessions ORDER BY created_at DESC").fetchall()

    def drop_all_sessions(self):
        self.conn.execute("DELETE FROM sessions")
        self.conn.commit()

    # ---------- настройки (пароль приложения) ----------
    def get_setting(self, key, default=None):
        r = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_setting(self, key, value):
        self.conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))
        self.conn.commit()

    def set_panel_password(self, pw: str):
        import os as _os
        self.set_setting("panel_pw_hash", self._pin_hash(pw, _os.urandom(16)))

    def check_panel_password(self, pw: str, env_pw: str) -> bool:
        import hmac
        hsh = self.get_setting("panel_pw_hash")
        if hsh:
            salt_hex, _ = hsh.split("$", 1)
            return hmac.compare_digest(self._pin_hash(pw, bytes.fromhex(salt_hex)), hsh)
        return bool(env_pw) and hmac.compare_digest(pw.encode(), env_pw.encode())

    def session(self, token):
        """Действующая сессия или None."""
        if not token:
            return None
        r = self.conn.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
        if not r or parse_iso(r["expires_at"]) <= now_utc():
            return None
        if not r["approved"] and now_utc() - parse_iso(r["created_at"]) > timedelta(minutes=10):
            return None   # вход не подтвердили за 10 минут
        return r

    def check_session(self, token) -> bool:
        return self.session(token) is not None

    def drop_session(self, token):
        self.conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        self.conn.commit()

    @staticmethod
    def _pin_hash(pin: str, salt: bytes) -> str:
        import hashlib
        return salt.hex() + "$" + hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000).hex()

    def set_pin(self, token, pin: str, unlock_minutes=5):
        import os as _os
        self.conn.execute(
            "UPDATE sessions SET pin_hash=?, pin_fails=0, unlocked_until=? WHERE token=?",
            (self._pin_hash(pin, _os.urandom(16)), iso(now_utc() + timedelta(minutes=unlock_minutes)), token))
        self.conn.commit()

    def check_pin(self, token, pin: str, unlock_minutes=5, max_fails=5):
        """Возвращает ('ok'|'bad'|'blocked', осталось_попыток)."""
        import hmac
        r = self.session(token)
        if not r or not r["pin_hash"]:
            return "blocked", 0
        salt_hex, _ = r["pin_hash"].split("$", 1)
        if hmac.compare_digest(self._pin_hash(pin, bytes.fromhex(salt_hex)), r["pin_hash"]):
            self.conn.execute("UPDATE sessions SET pin_fails=0, unlocked_until=? WHERE token=?",
                              (iso(now_utc() + timedelta(minutes=unlock_minutes)), token))
            self.conn.commit()
            return "ok", max_fails
        fails = r["pin_fails"] + 1
        if fails >= max_fails:
            self.drop_session(token)
            return "blocked", 0
        self.conn.execute("UPDATE sessions SET pin_fails=? WHERE token=?", (fails, token))
        self.conn.commit()
        return "bad", max_fails - fails

    def is_unlocked(self, r) -> bool:
        return bool(r and r["unlocked_until"] and parse_iso(r["unlocked_until"]) > now_utc())

    def touch(self, token, unlock_minutes=5):
        self.conn.execute("UPDATE sessions SET unlocked_until=? WHERE token=?",
                          (iso(now_utc() + timedelta(minutes=unlock_minutes)), token))
        self.conn.commit()

    # ---------- отпечаток пальца (WebAuthn) ----------
    def set_bio(self, token, cred_id, pubkey, counter):
        self.conn.execute("UPDATE sessions SET bio_cred_id=?, bio_pubkey=?, bio_counter=? WHERE token=?",
                          (cred_id, pubkey, counter, token))
        self.conn.commit()

    def clear_bio(self, token):
        self.conn.execute("UPDATE sessions SET bio_cred_id=NULL, bio_pubkey=NULL, bio_counter=0 WHERE token=?", (token,))
        self.conn.commit()

    def bio_ok(self, token, counter, unlock_minutes=5):
        self.conn.execute("UPDATE sessions SET bio_counter=?, pin_fails=0, unlocked_until=? WHERE token=?",
                          (counter, iso(now_utc() + timedelta(minutes=unlock_minutes)), token))
        self.conn.commit()

    def bio_fail(self, token, max_fails=5) -> int:
        r = self.session(token)
        if not r:
            return 0
        fails = r["pin_fails"] + 1
        if fails >= max_fails:
            self.drop_session(token)
            return 0
        self.conn.execute("UPDATE sessions SET pin_fails=? WHERE token=?", (fails, token))
        self.conn.commit()
        return max_fails - fails

    def lock(self, token):
        self.conn.execute("UPDATE sessions SET unlocked_until=NULL WHERE token=?", (token,))
        self.conn.commit()

    # ---------- отчёты ----------
    def stats(self, since_utc: datetime | None = None, creator_id=None) -> dict:
        """Статистика: создано за период, выдано за период, не выдано сейчас."""
        def agg(where, args):
            q = ("SELECT COUNT(*) n, COALESCE(SUM(amount_usd),0) usd, COALESCE(SUM(amount_uzs),0) uzs "
                 "FROM transfers WHERE " + where)
            if creator_id:
                q += " AND creator_id=?"
                args = list(args) + [creator_id]
            r = self.conn.execute(q, args).fetchone()
            return {"n": r["n"], "usd": r["usd"], "uzs": r["uzs"]}

        since = iso(since_utc) if since_utc else "0000-00-00 00:00:00"
        return {
            "created": agg("created_at>=? AND status!=?", (since, ST_CANCELLED)),
            "issued": agg("status=? AND issued_at>=?", (ST_ISSUED, since)),
            "pending": agg("status=?", (ST_PENDING,)),
            "cancelled": agg("status=? AND created_at>=?", (ST_CANCELLED, since)),
        }

    def issued_between(self, start_utc, end_utc, issued_by=None):
        """Выданные переводы за период (по времени выдачи)."""
        q = "SELECT * FROM transfers WHERE status=? AND issued_at>=? AND issued_at<?"
        a = [ST_ISSUED, iso(start_utc), iso(end_utc)]
        if issued_by:
            q += " AND issued_by=?"
            a.append(issued_by)
        return self.conn.execute(q + " ORDER BY issued_at", a).fetchall()

    def all_transfers(self, creator_id=None):
        q = "SELECT * FROM transfers"
        args = []
        if creator_id:
            q += " WHERE creator_id=?"
            args.append(creator_id)
        return self.conn.execute(q + " ORDER BY id", args).fetchall()
