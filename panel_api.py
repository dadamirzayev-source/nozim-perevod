"""Логика веб-панели НОЗИМа. Без веб-фреймворка, чтобы её легко было проверять.

Каждая операция возвращает (результат, события). События — уведомления в Telegram,
которые web.py отправляет через бота: {"to": [id...], "text": "...", "tid": 12} или
{"journal": "..."}.
"""
import html
from datetime import datetime, timedelta, timezone

from common import (ADMIN_ID, PAGE, ROLE_NAMES, STATUS, TZ, money, num, parse_amount,
                    parse_when)
from db import (EDITABLE_FIELDS, ROLE_ADMIN, ROLE_CASHIER, ROLE_SENDER, ST_CANCELLED,
                ST_ISSUED, ST_PENDING, now_utc, parse_iso)

h = html.escape


class ApiError(Exception):
    pass


def _ts(s):
    """Время для панели: ISO с часовым поясом Ташкента."""
    return parse_iso(s).astimezone(TZ).isoformat() if s else None


def _short(t):
    return (f"№{t['id']}: {h(t['sender_name'])} → <b>{h(t['recipient_name'])}</b>, "
            f"{money(t['amount_usd'], t['amount_uzs'])}")


class PanelAPI:
    def __init__(self, db):
        self.db = db
        self.actor = ADMIN_ID

    # ---------- помощники ----------
    def _cashiers(self):
        return [u["tg_id"] for u in self.db.users(ROLE_CASHIER)]

    def _t(self, tid):
        t = self.db.get_transfer(int(tid))
        if not t:
            raise ApiError("Перевод не найден")
        return t

    def _row(self, t):
        return {
            "id": t["id"], "status": t["status"], "status_text": STATUS[t["status"]],
            "code": t["code"], "amount_usd": t["amount_usd"], "amount_uzs": t["amount_uzs"],
            "amount_text": money(t["amount_usd"], t["amount_uzs"]),
            "sender_name": t["sender_name"], "sender_phone": t["sender_phone"],
            "recipient_name": t["recipient_name"], "recipient_phone": t["recipient_phone"],
            "creator_id": t["creator_id"], "creator": self.db.user_name(t["creator_id"]),
            "created_at": _ts(t["created_at"]), "issued_at": _ts(t["issued_at"]),
            "issued_by": (self.db.user_name(t["issued_by"]) + (" (из кассы)" if self.db.issued_from_cash(t["id"])
                          else " (лично)")) if t["issued_by"] else None,
            "has_check": bool(t["check_file_id"]), "comments": self.db.comment_count(t["id"]),
            "check_verdict": (self.db.check_result(t) or {}).get("verdict"),
            "received_by": self.db.user_name(t["received_by"]) if t["received_by"] else None,
            "received_at": _ts(t["received_at"]),
        }

    # ---------- переводы ----------
    def list_transfers(self, status="pending", q="", creator=None, offset=0, limit=50):
        creator = int(creator) if creator else None
        if q:
            rows = self.db.search(q, creator_id=creator, limit=limit)
            if status and status != "all":
                rows = [r for r in rows if r["status"] == status]
            total = len(rows)
        else:
            st = None if status in (None, "", "all") else status
            rows = self.db.list_transfers(st, creator, limit, int(offset))
            total = self.db.count_transfers(st, creator)
        return {"items": [self._row(r) for r in rows], "total": total}

    def detail(self, tid):
        t = self._t(tid)
        d = self._row(t)
        cr = self.db.check_result(t)
        if cr:
            import checks
            d["check_lines"] = checks.summary_lines(cr)
        d["comments_list"] = [{"author": self.db.user_name(c["author_id"]), "text": c["text"],
                               "at": _ts(c["created_at"])} for c in self.db.comments(t["id"])]
        d["reminders"] = [{"at": _ts(r["remind_at"]), "text": r["text"],
                           "who": self.db.user_name(r["user_id"])} for r in self.db.reminders_for(t["id"])]
        d["history"] = [{"at": _ts(a["created_at"]), "who": self.db.user_name(a["user_id"]),
                         "action": a["action"], "details": a["details"]} for a in self.db.audit_for(t["id"])]
        return d

    def create(self, data, check_file_id=None, check_result=None):
        req = ["sender_name", "sender_phone", "recipient_name", "recipient_phone"]
        for k in req:
            if not str(data.get(k, "")).strip():
                raise ApiError("Заполните все поля отправителя и получателя")
        usd = parse_amount(str(data.get("amount_usd") or "0"))
        uzs = parse_amount(str(data.get("amount_uzs") or "0"))
        if usd is None or uzs is None:
            raise ApiError("Неверная сумма")
        if usd == 0 and uzs == 0:
            raise ApiError("Укажите сумму в USD или в сумах")
        tid = self.db.create_transfer(self.actor, data["sender_name"].strip(), data["sender_phone"].strip(),
                                      check_file_id, usd, int(round(uzs)),
                                      data["recipient_name"].strip(), data["recipient_phone"].strip(),
                                      check_result=check_result)
        if str(data.get("comment", "")).strip():
            self.db.add_comment(tid, self.actor, data["comment"].strip())
        t = self._t(tid)
        warn = ""
        if (check_result or {}).get("verdict") == "suspicious":
            import checks
            warn = "\n" + "\n".join(h(x) for x in checks.summary_lines(check_result))
        ev = [{"to": self._cashiers(), "text": f"🆕 Новый перевод от {h(self.db.user_name(self.actor))}\n{_short(t)}{warn}",
               "tid": tid},
              {"journal": f"🆕 Создан {_short(t)} ({h(self.db.user_name(self.actor))}, панель)"}]
        return self.detail(tid), ev

    def issue(self, tid):
        # из приложения выдаёт НОЗИМ лично — касса раздатчика не меняется
        ok, err = self.db.issue(int(tid), self.actor, from_cash=False)
        if not ok:
            raise ApiError(err)
        t = self._t(tid)
        bal = self.db.balance()
        msg = (f"✅ Выдан {_short(t)}\nВыдал: {h(self.db.user_name(self.actor))}\n"
               f"(выдан лично, касса не менялась)")
        return self.detail(tid), [{"to": [t["creator_id"]], "text": msg, "tid": t["id"]}, {"journal": msg}]

    def _simple(self, tid, fn, label, notify_cashiers=True):
        t = self._t(tid)
        if not fn(int(tid), self.actor):
            raise ApiError("Это действие не подходит для текущего статуса перевода")
        msg = f"{label} {_short(t)}"
        to = [t["creator_id"]] + (self._cashiers() if notify_cashiers else [])
        ev = [{"to": to, "text": msg, "tid": None if label.startswith("🗑") else t["id"]},
              {"journal": msg + " (панель)"}]
        return ev

    def cancel(self, tid):
        ev = self._simple(tid, self.db.cancel, "❌ Отменён")
        return self.detail(tid), ev

    def restore(self, tid):
        ev = self._simple(tid, self.db.restore, "♻️ Восстановлен")
        return self.detail(tid), ev

    def undo(self, tid):
        ev = self._simple(tid, self.db.undo_issue, "↩️ Отменена выдача")
        return self.detail(tid), ev

    def delete(self, tid):
        ev = self._simple(tid, self.db.delete, "🗑 Удалён", notify_cashiers=False)
        return {"deleted": int(tid)}, ev

    def new_code(self, tid):
        t = self._t(tid)
        try:
            code = self.db.regenerate_code(t["id"], self.actor)
        except ValueError as e:
            raise ApiError(str(e))
        return self.detail(tid), [{"to": self._cashiers() + [t["creator_id"]],
                                   "text": f"🔐 У перевода №{t['id']} новый секретный код: <b>{code}</b>",
                                   "tid": t["id"]}]

    def edit(self, tid, field, value):
        t = self._t(tid)
        if field not in EDITABLE_FIELDS:
            raise ApiError("Это поле нельзя изменить")
        if field in ("amount_usd", "amount_uzs"):
            v = parse_amount(str(value))
            if v is None:
                raise ApiError("Неверная сумма")
            value = int(round(v)) if field == "amount_uzs" else v
            other = t["amount_uzs"] if field == "amount_usd" else t["amount_usd"]
            if value == 0 and not other:
                raise ApiError("Обе суммы не могут быть нулевыми")
        else:
            value = str(value).strip()
            if not value:
                raise ApiError("Пустое значение")
        try:
            self.db.update_field(t["id"], field, value, self.actor)
        except ValueError as e:
            raise ApiError(str(e))
        return self.detail(tid), [{"journal": f"✏️ {h(self.db.user_name(self.actor))} изменил перевод "
                                              f"№{t['id']}: {EDITABLE_FIELDS[field]} (панель)"}]

    def set_check(self, tid, file_id):
        t = self._t(tid)
        try:
            self.db.update_field(t["id"], "check_file_id", file_id, self.actor)
        except ValueError as e:
            raise ApiError(str(e))
        return self.detail(tid), []

    def comment(self, tid, text):
        t = self._t(tid)
        text = str(text or "").strip()
        if not text:
            raise ApiError("Пустой комментарий")
        self.db.add_comment(t["id"], self.actor, text)
        name = h(self.db.user_name(self.actor))
        return self.detail(tid), [
            {"to": [t["creator_id"]] + self._cashiers(), "text": f"💬 {name} → перевод №{t['id']}:\n{h(text)}",
             "tid": t["id"]},
            {"journal": f"💬 {name} → №{t['id']}: {h(text[:300])}"}]

    def reminder(self, tid, when, text):
        t = self._t(tid)
        dt = None
        when = str(when or "").strip()
        if "T" in when:  # из поля datetime-local браузера: 2026-12-05T10:00
            try:
                dt = datetime.fromisoformat(when).replace(tzinfo=TZ).astimezone(timezone.utc)
            except ValueError:
                dt = None
        else:
            dt = parse_when(when)
        if not dt or dt <= now_utc():
            raise ApiError("Неверное время напоминания (оно должно быть в будущем)")
        self.db.add_reminder(t["id"], self.actor, dt, str(text or "").strip() or "Проверить перевод")
        return self.detail(tid), []

    # ---------- касса ----------
    def cash(self):
        bal = self.db.balance()
        pend = self.db.stats()["pending"]
        kinds = {"deposit": "Приход", "withdraw": "Расход", "issue": "Выдача", "reversal": "Возврат"}
        me = self.db.get_user(self.actor)
        reqs = []
        for r in self.db.cash_requests("pending"):
            reqs.append({"id": r["id"], "kind": r["kind"], "currency": r["currency"], "amount": r["amount"],
                         "note": r["note"] or "", "at": _ts(r["created_at"]),
                         "who": self.db.user_name(r["created_by"]),
                         "can_decide": self.db.can_decide(r, me), "mine": r["created_by"] == self.actor})
        return {
            "usd": bal["USD"], "uzs": bal["UZS"],
            "pending": pend, "rest_usd": bal["USD"] - pend["usd"], "rest_uzs": bal["UZS"] - pend["uzs"],
            "requests": reqs,
            "history": [{"at": _ts(o["created_at"]), "kind": kinds.get(o["kind"], o["kind"]),
                         "currency": o["currency"], "amount": o["amount"], "transfer_id": o["transfer_id"],
                         "who": self.db.user_name(o["user_id"]), "note": o["note"] or ""}
                        for o in self.db.cash_history(100)],
        }

    def _req_line(self, r):
        kind = "➕ Приход в кассу" if r["kind"] == "deposit" else "➖ Расход из кассы"
        amt = f"${num(r['amount'])}" if r["currency"] == "USD" else f"{num(r['amount'])} сум"
        return (f"{kind} #{r['id']}: <b>{amt}</b>\nЗаписал: {h(self.db.user_name(r['created_by']))}"
                + (f"\n💬 {h(r['note'])}" if r["note"] else ""))

    def cash_op(self, kind, currency, amount, note=""):
        """НОЗИМ даёт деньги раздатчику (приход) или забирает (расход) — подтверждает раздатчик."""
        if currency not in ("USD", "UZS") or kind not in ("deposit", "withdraw"):
            raise ApiError("Неверная операция")
        v = parse_amount(str(amount))
        if not v:
            raise ApiError("Введите сумму больше нуля")
        rid = self.db.create_cash_request(kind, currency, v, self.actor, str(note or "").strip())
        r = self.db.get_cash_request(rid)
        line = self._req_line(r)
        return self.cash(), [
            {"to": self._cashiers(), "cash_req": rid,
             "text": f"🔔 <b>Нужно ваше подтверждение</b>\n{line}\n\n"
                     f"Подтвердите, только если сумма верная и деньги действительно получены/переданы."},
            {"journal": f"📝 {line} — ждёт подтверждения (приложение)"}]

    def cash_decide(self, rid, approve):
        me = self.db.get_user(self.actor)
        ok, err = self.db.decide_cash_request(int(rid), me, bool(approve))
        if not ok:
            raise ApiError(err)
        r = self.db.get_cash_request(int(rid))
        res = "✅ Подтверждено" if approve else "❌ Отклонено"
        bal = self.db.balance()
        tail = f"\nОстаток кассы: <b>{money(bal['USD'], bal['UZS'])}</b>" if approve else ""
        msg = f"{res}: {h(me['name'])}\n{self._req_line(r)}{tail}"
        return self.cash(), [{"to": [r["created_by"]], "text": msg, "tid": None}, {"journal": msg}]

    def cash_cancel(self, rid):
        me = self.db.get_user(self.actor)
        if not self.db.cancel_cash_request(int(rid), me):
            raise ApiError("Отозвать нельзя: запись уже обработана")
        return self.cash(), []

    # ---------- отчёт ----------
    def report(self, period="today"):
        now = datetime.now(TZ)
        since = None
        if period == "today":
            since = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period in ("7", "30"):
            since = now - timedelta(days=int(period))
        since = since.astimezone(timezone.utc) if since else None
        creators = []
        for cr in self.db.creators():
            s = self.db.stats(since, cr["tg_id"])
            if cr["active"] or s["created"]["n"] or s["pending"]["n"]:
                item = {"id": cr["tg_id"], "name": cr["name"], "role": ROLE_NAMES[cr["role"]], **s}
                if cr["role"] == ROLE_SENDER:
                    item["settle"] = self.db.settlement(cr["tg_id"], since)
                creators.append(item)
        me = self.db.get_user(self.actor)
        pays = [{"id": x["id"], "sender": self.db.user_name(x["sender_id"]), "currency": x["currency"],
                 "amount": x["amount"], "note": x["note"] or "", "at": _ts(x["created_at"]),
                 "who": self.db.user_name(x["created_by"]), "can_decide": self.db.can_decide_payment(x, me),
                 "mine": x["created_by"] == self.actor} for x in self.db.payments(None, "pending")]
        return {"period": period, "cash": {k: v for k, v in self.cash().items() if k != "history"},
                "creators": creators, "total": self.db.stats(since), "payments_pending": pays}

    # ---------- расчёты с отправителями ----------
    def _pay_line(self, x):
        amt = f"${num(x['amount'])}" if x["currency"] == "USD" else f"{num(x['amount'])} сум"
        return (f"🤝 {h(self.db.user_name(x['sender_id']))} → {h(self.db.user_name(ADMIN_ID))} #{x['id']}: <b>{amt}</b>"
                + (f"\n💬 {h(x['note'])}" if x["note"] else ""))

    def payment_create(self, sid, currency, amount, note=""):
        u = self.db.get_user(int(sid))
        if not u or u["role"] != ROLE_SENDER:
            raise ApiError("Отправитель не найден")
        v = parse_amount(str(amount))
        if not v or currency not in ("USD", "UZS"):
            raise ApiError("Введите сумму больше нуля")
        pid = self.db.create_payment(int(sid), currency, v, self.actor, str(note or "").strip())
        x = self.db.get_payment(pid)
        return self.report("all"), [
            {"to": [int(sid)], "pay_req": pid,
             "text": f"🔔 <b>Нужно ваше подтверждение</b>\n{self._pay_line(x)}\n\n"
                     f"Подтвердите, только если деньги действительно переданы и сумма верная."},
            {"journal": f"📝 {self._pay_line(x)} — ждёт подтверждения (приложение)"}]

    def payment_decide(self, pid, approve):
        me = self.db.get_user(self.actor)
        ok, err = self.db.decide_payment(int(pid), me, bool(approve))
        if not ok:
            raise ApiError(err)
        x = self.db.get_payment(int(pid))
        d = self.db.settlement(x["sender_id"])["debt"]
        msg = (f"{'✅ Подтверждено' if approve else '❌ Отклонено'}: {h(me['name'])}\n{self._pay_line(x)}\n"
               f"Долг: ${num(d['USD'])} | {num(d['UZS'])} сум")
        return self.report("all"), [{"to": [x["created_by"]], "text": msg, "tid": None}, {"journal": msg}]

    def payment_cancel(self, pid):
        if not self.db.cancel_payment(int(pid), self.db.get_user(self.actor)):
            raise ApiError("Отозвать нельзя: запись уже обработана")
        return self.report("all"), []

    # ---------- пользователи ----------
    def users(self):
        return [{"id": u["tg_id"], "name": u["name"], "role": u["role"], "role_text": ROLE_NAMES[u["role"]]}
                for u in self.db.users()]

    def user_save(self, uid, name, role):
        try:
            uid = int(uid)
        except (TypeError, ValueError):
            raise ApiError("ID должен быть числом")
        name = str(name or "").strip()
        if not name:
            raise ApiError("Введите имя")
        if uid == ADMIN_ID:
            role = ROLE_ADMIN
        elif role not in (ROLE_SENDER, ROLE_CASHIER):
            raise ApiError("Неверная роль")
        is_new = self.db.get_user(uid) is None
        self.db.upsert_user(uid, name, role)
        self.db.log(self.actor, "user", None, f"panel save {uid} {name} {role}")
        ev = []
        if is_new:
            ev.append({"to": [uid], "text": f"Вас добавили в бот переводов как «{ROLE_NAMES[role]}». "
                                            f"Нажмите /start", "tid": None})
        return self.users(), ev

    def user_remove(self, uid):
        if not self.db.deactivate_user(int(uid)):
            raise ApiError("Пользователь не найден (админа отключить нельзя)")
        self.db.log(self.actor, "user", None, f"panel remove {uid}")
        return self.users(), []

    def meta(self):
        return {"admin_name": self.db.user_name(ADMIN_ID), "page": PAGE,
                "creators": [{"id": c["tg_id"], "name": c["name"]} for c in self.db.creators()],
                "fields": EDITABLE_FIELDS,
                "statuses": {ST_PENDING: STATUS[ST_PENDING], ST_ISSUED: STATUS[ST_ISSUED],
                             ST_CANCELLED: STATUS[ST_CANCELLED]}}
