"""Веб-панель НОЗИМа (из неё же собирается APK). Работает в том же процессе, что и бот.

aiohttp устанавливается вместе с aiogram, отдельно ставить не нужно.
"""
import hmac
import io
import json
import logging
import os
import time
import uuid

from aiohttp import web

from common import ADMIN_ID, PANEL_HOST, PANEL_PASSWORD, PANEL_PORT, UPLOAD_DIR
import asyncio
import checks
import webauthn
from panel_api import ApiError, PanelAPI

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
COOKIE = "nz_sess"
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"}
_fails: dict[str, list[float]] = {}
LOCK_MIN = 5            # через сколько минут бездействия приложение снова просит PIN
MAX_PIN_FAILS = 5       # после стольких неверных PIN устройство отключается
PIN_FREE = {"/api/session", "/api/pin/set", "/api/unlock", "/api/lock", "/api/logout",
            "/api/bio/options", "/api/bio/unlock"}
APPROVAL_FREE = {"/api/session", "/api/logout"}
OPEN_PATHS = {"/api/login", "/api/recover"}
_last_recover = [0.0]


def device_name(ua: str) -> str:
    import re as _re
    m = _re.search(r"\(([^)]*)\)", ua or "")
    inside = m.group(1) if m else (ua or "неизвестно")
    parts = [x.strip() for x in inside.split(";") if x.strip() and x.strip() not in ("Linux", "U", "wv", "K")]
    name = ", ".join(parts[:3]) or "неизвестно"
    if "Android" in (ua or "") and "wv" in (ua or ""):
        name += " (приложение)"
    return name[:80]


def _ip(req):
    fwd = req.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (req.remote or "?")


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _sniff(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"%PDF":
        return "application/pdf"
    return "application/octet-stream"


class Panel:
    def __init__(self, ctx):
        self.ctx = ctx              # модуль бота: db, bot, notify, journal
        self.api = PanelAPI(ctx.db)

    # ---------- уведомления в Telegram ----------
    async def dispatch(self, events):
        for e in events:
            try:
                if "journal" in e:
                    await self.ctx.journal(e["journal"])
                elif "pay_req" in e:
                    for uid in set(e["to"]):
                        await self.ctx.send(uid, e["text"], self.ctx.pay_kb(e["pay_req"]))
                elif "cash_req" in e:
                    for uid in set(e["to"]):
                        if uid != ADMIN_ID:
                            await self.ctx.send(uid, e["text"], self.ctx.req_kb(e["cash_req"]))
                else:
                    await self.ctx.notify(e["to"], e["text"], e.get("tid"), exclude=ADMIN_ID)
            except Exception as ex:
                logging.warning("panel event failed: %s", ex)

    async def run(self, fn, *a):
        try:
            res, ev = fn(*a)
        except ApiError as e:
            return _json({"error": str(e)}, 400)
        await self.dispatch(ev)
        return _json(res)

    # ---------- вход ----------
    @web.middleware
    async def auth_mw(self, req, handler):
        p = req.path
        if p.startswith("/api/") and p not in OPEN_PATHS:
            token = req.cookies.get(COOKIE)
            sess = self.ctx.db.session(token)
            if not sess:
                return _json({"error": "auth"}, 401)
            if not sess["approved"] and p not in APPROVAL_FREE:
                return _json({"error": "approval"}, 403)
            if p not in PIN_FREE:
                if not sess["pin_hash"]:
                    return _json({"error": "pin_setup"}, 428)
                if not self.ctx.db.is_unlocked(sess):
                    return _json({"error": "locked"}, 423)
                self.ctx.db.touch(token, LOCK_MIN)
        resp = await handler(req)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if p.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------- PIN ----------
    async def session_info(self, req):
        s = self.ctx.db.session(req.cookies.get(COOKIE))
        return _json({"pin_set": bool(s["pin_hash"]), "unlocked": self.ctx.db.is_unlocked(s),
                      "approved": bool(s["approved"]), "bio": bool(s["bio_cred_id"])})

    # ---------- отпечаток пальца / Face ID ----------
    @staticmethod
    def _rp(req):
        host = (req.headers.get("X-Forwarded-Host") or req.host or "").split(":")[0]
        return host, "https://" + host

    async def bio_reg_options(self, req):
        rp, _ = self._rp(req)
        return _json(webauthn.registration_options(req.cookies.get(COOKIE), rp, self.ctx.ADMIN_NAME))

    async def bio_register(self, req):
        token = req.cookies.get(COOKIE)
        rp, origin = self._rp(req)
        try:
            r = webauthn.verify_registration(token, rp, origin, await req.json())
        except (ValueError, KeyError) as e:
            return _json({"error": f"Не удалось включить: {e}"}, 400)
        self.ctx.db.set_bio(token, r["cred_id"], r["public_pem"], r["counter"])
        await self.ctx.journal("👆 На устройстве включён вход по отпечатку пальца")
        return _json({"ok": True})

    async def bio_disable(self, req):
        self.ctx.db.clear_bio(req.cookies.get(COOKIE))
        return _json({"ok": True})

    async def bio_options(self, req):
        token = req.cookies.get(COOKIE)
        s = self.ctx.db.session(token)
        if not s["approved"] or not s["bio_cred_id"] or not s["pin_hash"]:
            return _json({"error": "Отпечаток не включён"}, 400)
        rp, _ = self._rp(req)
        return _json(webauthn.assertion_options(token, rp, s["bio_cred_id"]))

    async def bio_unlock(self, req):
        token = req.cookies.get(COOKIE)
        s = self.ctx.db.session(token)
        rp, origin = self._rp(req)
        try:
            cnt = webauthn.verify_assertion(token, rp, origin, await req.json(), s["bio_cred_id"],
                                            s["bio_pubkey"], s["bio_counter"])
        except (ValueError, KeyError, TypeError) as e:
            left = self.ctx.db.bio_fail(token, MAX_PIN_FAILS)
            if not left:
                msg = "⚠️ Много неудачных попыток входа по отпечатку. Устройство отключено."
                await self.ctx.notify([ADMIN_ID], msg)
                resp = _json({"error": "Устройство отключено. Войдите по паролю."}, 401)
                resp.del_cookie(COOKIE, path="/")
                return resp
            return _json({"error": f"Отпечаток не принят: {e}"}, 403)
        self.ctx.db.bio_ok(token, cnt, LOCK_MIN)
        return _json({"ok": True})

    async def pin_set(self, req):
        token = req.cookies.get(COOKIE)
        s = self.ctx.db.session(token)
        if s["pin_hash"] and not self.ctx.db.is_unlocked(s):
            return _json({"error": "Сначала введите текущий PIN"}, 423)
        pin = str((await req.json()).get("pin", ""))
        if not (pin.isdigit() and 4 <= len(pin) <= 6):
            return _json({"error": "PIN — от 4 до 6 цифр"}, 400)
        self.ctx.db.set_pin(token, pin, LOCK_MIN)
        return _json({"ok": True})

    async def unlock(self, req):
        token = req.cookies.get(COOKIE)
        pin = str((await req.json()).get("pin", ""))
        res, left = self.ctx.db.check_pin(token, pin, LOCK_MIN, MAX_PIN_FAILS)
        if res == "ok":
            return _json({"ok": True})
        if res == "bad":
            return _json({"error": f"Неверный PIN. Осталось попыток: {left}", "left": left}, 403)
        msg = f"⚠️ В приложении {MAX_PIN_FAILS} раз ввели неверный PIN. Это устройство отключено (IP {_ip(req)})."
        await self.ctx.notify([ADMIN_ID], msg)
        await self.ctx.journal(msg)
        resp = _json({"error": "Слишком много неверных PIN. Войдите заново по паролю."}, 401)
        resp.del_cookie(COOKIE, path="/")
        return resp

    async def lock(self, req):
        self.ctx.db.lock(req.cookies.get(COOKIE))
        return _json({"ok": True})

    async def login(self, req):
        ip = _ip(req)
        now = time.time()
        recent = [t for t in _fails.get(ip, []) if now - t < 900]
        _fails[ip] = recent
        if len(recent) >= 5:
            return _json({"error": "Слишком много попыток. Подождите 15 минут."}, 429)
        try:
            data = await req.json()
        except Exception:
            data = {}
        if not self.ctx.db.check_panel_password(str(data.get("password", "")), PANEL_PASSWORD):
            recent.append(now)
            logging.warning("Неверный пароль панели с %s", ip)
            if len(recent) >= 3:
                await self.ctx.notify([ADMIN_ID], f"⚠️ Неверный пароль приложения {len(recent)} раз подряд (IP {ip}).")
            return _json({"error": "Неверный пароль"}, 403)
        ua = req.headers.get("User-Agent", "")
        token = self.ctx.db.new_session(device=ua, ip=ip, approved=False)
        sid = self.ctx.db.session_id(token)
        resp = _json({"ok": True, "approval": True})
        secure = req.secure or req.headers.get("X-Forwarded-Proto") == "https"
        resp.set_cookie(COOKIE, token, max_age=30 * 86400, httponly=True, secure=secure,
                        samesite="Strict", path="/")
        await self.ctx.send(ADMIN_ID,
                            f"🔐 <b>Вход в приложение с нового устройства</b>\n"
                            f"Устройство: {self.ctx.h(device_name(ua))}\nIP: {ip}\n\n"
                            f"Если это вы — нажмите «Разрешить». Если нет — «Запретить» и смените пароль.",
                            self.ctx.dev_kb(sid))
        await self.ctx.journal(f"🔐 Запрос входа в приложение (IP {ip}, {self.ctx.h(device_name(ua))})")
        return resp

    async def recover(self, req):
        """«Забыли пароль?» — новый пароль может получить только НОЗИМ в своём Telegram."""
        now = time.time()
        if now - _last_recover[0] < 60:
            return _json({"ok": True, "message": "Запрос уже отправлен НОЗИМу в Telegram. Повторить можно через минуту."})
        _last_recover[0] = now
        sent = await self.ctx.send(ADMIN_ID,
                                   f"🔑 В приложении нажали «Забыли пароль?» (IP {_ip(req)}).\n"
                                   f"Если это вы — нажмите кнопку ниже. Все телефоны выйдут из приложения.\n"
                                   f"(Новый пароль можно создать и командой /newpass)",
                                   self.ctx.newpw_kb())
        if not sent:
            return _json({"ok": False, "message": "Бот не смог написать НОЗИМу. НОЗИМ: откройте Telegram-бота, "
                                                  "нажмите /start, затем отправьте команду /newpass."})
        return _json({"ok": True, "message": "НОЗИМу в Telegram отправлена кнопка «Создать новый пароль». "
                                             "Нажмите её — бот пришлёт новый пароль."})

    async def logout(self, req):
        self.ctx.db.drop_session(req.cookies.get(COOKIE))
        resp = _json({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    # ---------- файлы чеков ----------
    async def _save_upload(self, field) -> str:
        ext = os.path.splitext(field.filename or "")[1].lower() or ".jpg"
        if ext not in ALLOWED_EXT:
            raise ApiError("Чек: допустимы фото (jpg, png, webp, heic) или pdf")
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}{ext}")
        size = 0
        with open(path, "wb") as f:
            while chunk := await field.read_chunk():
                size += len(chunk)
                if size > 10 * 1024 * 1024:
                    f.close()
                    os.remove(path)
                    raise ApiError("Файл больше 10 МБ")
                f.write(chunk)
        return "local:" + path

    async def _read_multipart(self, req):
        data, file_id = {}, None
        reader = await req.multipart()
        while (part := await reader.next()) is not None:
            if part.name == "check" and part.filename:
                file_id = await self._save_upload(part)
            elif part.name:
                data[part.name] = await part.text()
        return data, file_id

    async def get_check(self, req):
        t = self.ctx.db.get_transfer(int(req.match_info["id"]))
        if not t or not t["check_file_id"]:
            raise web.HTTPNotFound()
        fid = t["check_file_id"]
        if fid.startswith("local:"):
            path = fid[6:]
            if not os.path.exists(path):
                raise web.HTTPNotFound()
            with open(path, "rb") as f:
                body = f.read()
        else:
            buf = await self.ctx.bot.download(fid[4:] if fid.startswith("doc:") else fid, destination=io.BytesIO())
            body = buf.getvalue()
        return web.Response(body=body, content_type=_sniff(body),
                            headers={"Cache-Control": "private, max-age=86400"})

    # ---------- API ----------
    async def meta(self, req):
        return _json(self.api.meta())

    async def transfers(self, req):
        q = req.query
        return _json(self.api.list_transfers(q.get("status", "pending"), q.get("q", ""), q.get("creator"),
                                             int(q.get("offset", 0) or 0)))

    async def transfer(self, req):
        try:
            return _json(self.api.detail(req.match_info["id"]))
        except ApiError as e:
            return _json({"error": str(e)}, 404)

    def _valid_ref(self, ref):
        """Ссылка на чек, загруженный на шаге проверки (только из папки uploads)."""
        if not ref or not ref.startswith("local:"):
            return None
        path = os.path.normpath(ref[6:])
        if os.path.dirname(path) != os.path.normpath(UPLOAD_DIR) or not os.path.isfile(path):
            return None
        return "local:" + path

    async def _analyze(self, ref, usd, uzs, exclude_tid=None):
        if not ref:
            return {"verdict": "attention", "flags": [{"level": "low", "text": "Чек не приложен"}], "info": {}}
        path = ref[6:]
        with open(path, "rb") as f:
            data = f.read()
        from common import parse_amount
        u = parse_amount(str(usd or "0")) or 0
        z = parse_amount(str(uzs or "0")) or 0
        snap = checks.Snapshot(self.ctx.db, exclude_tid)
        return await asyncio.to_thread(checks.analyze, data, path, u, z, snap, exclude_tid)

    async def analyze(self, req):
        """Шаг 1: загрузить чек и проверить его. Перевод ещё не создаётся."""
        try:
            data, fid = await self._read_multipart(req)
        except ApiError as e:
            return _json({"error": str(e)}, 400)
        res = await self._analyze(fid, data.get("amount_usd"), data.get("amount_uzs"))
        return _json({"ref": fid, "result": res, "lines": checks.summary_lines(res)})

    async def create(self, req):
        """Шаг 2: создать перевод — только с подтверждением «деньги поступили»."""
        try:
            data, fid = await self._read_multipart(req)
        except ApiError as e:
            return _json({"error": str(e)}, 400)
        if data.get("received") != "1":
            return _json({"error": "Подтвердите, что деньги поступили на счёт"}, 400)
        ref = fid or self._valid_ref(data.get("check_ref"))
        res = await self._analyze(ref, data.get("amount_usd"), data.get("amount_uzs"))
        return await self.run(self.api.create, data, ref, res)

    async def upload_check(self, req):
        try:
            _, fid = await self._read_multipart(req)
            if not fid:
                raise ApiError("Файл не получен")
        except ApiError as e:
            return _json({"error": str(e)}, 400)
        tid = int(req.match_info["id"])
        resp = await self.run(self.api.set_check, tid, fid)
        if resp.status == 200:
            t = self.ctx.db.get_transfer(tid)
            res = await self._analyze(fid, t["amount_usd"], t["amount_uzs"], exclude_tid=tid)
            self.ctx.db.set_check_result(tid, res)
            return _json(self.api.detail(tid))
        return resp

    async def action(self, req):
        tid, act = req.match_info["id"], req.match_info["action"]
        try:
            body = await req.json() if req.can_read_body else {}
        except Exception:
            body = {}
        simple = {"issue": self.api.issue, "cancel": self.api.cancel, "restore": self.api.restore,
                  "undo": self.api.undo, "delete": self.api.delete, "newcode": self.api.new_code}
        if act in simple:
            return await self.run(simple[act], tid)
        if act == "edit":
            return await self.run(self.api.edit, tid, body.get("field"), body.get("value"))
        if act == "comment":
            return await self.run(self.api.comment, tid, body.get("text"))
        if act == "reminder":
            return await self.run(self.api.reminder, tid, body.get("when"), body.get("text"))
        raise web.HTTPNotFound()

    async def cash(self, req):
        return _json(self.api.cash())

    async def cash_op(self, req):
        b = await req.json()
        return await self.run(self.api.cash_op, b.get("kind"), b.get("currency"), b.get("amount"), b.get("note"))

    async def payment_act(self, req):
        pid, act = req.match_info["id"], req.match_info["action"]
        if act == "cancel":
            return await self.run(self.api.payment_cancel, pid)
        if act in ("confirm", "reject"):
            return await self.run(self.api.payment_decide, pid, act == "confirm")
        raise web.HTTPNotFound()

    async def cash_req(self, req):
        rid, act = req.match_info["id"], req.match_info["action"]
        if act == "cancel":
            return await self.run(self.api.cash_cancel, rid)
        if act in ("confirm", "reject"):
            return await self.run(self.api.cash_decide, rid, act == "confirm")
        raise web.HTTPNotFound()

    async def report(self, req):
        return _json(self.api.report(req.query.get("period", "today")))

    async def users(self, req):
        return _json(self.api.users())

    async def user_save(self, req):
        b = await req.json()
        return await self.run(self.api.user_save, b.get("id"), b.get("name"), b.get("role"))

    async def user_remove(self, req):
        return await self.run(self.api.user_remove, req.match_info["id"])

    async def export(self, req):
        from common import export_csv
        from datetime import datetime
        from common import TZ
        data = export_csv(self.ctx.db)
        name = f"perevody_{datetime.now(TZ):%Y-%m-%d}.csv"
        return web.Response(body=data, content_type="text/csv", charset="utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ---------- статика ----------
    async def index(self, req):
        return web.FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})

    async def sw(self, req):
        return web.FileResponse(os.path.join(STATIC, "sw.js"),
                                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    async def manifest(self, req):
        return web.FileResponse(os.path.join(STATIC, "manifest.webmanifest"),
                                headers={"Content-Type": "application/manifest+json"})

    async def assetlinks(self, req):
        path = os.path.join(HERE, "assetlinks.json")
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "application/json"})

    def app(self):
        app = web.Application(middlewares=[self.auth_mw], client_max_size=12 * 1024 * 1024)
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/sw.js", self.sw)
        r.add_get("/manifest.webmanifest", self.manifest)
        r.add_get("/.well-known/assetlinks.json", self.assetlinks)
        r.add_static("/static/", STATIC)
        r.add_post("/api/login", self.login)
        r.add_post("/api/logout", self.logout)
        r.add_post("/api/recover", self.recover)
        r.add_get("/api/session", self.session_info)
        r.add_post("/api/pin/set", self.pin_set)
        r.add_post("/api/unlock", self.unlock)
        r.add_post("/api/lock", self.lock)
        r.add_post("/api/bio/register/options", self.bio_reg_options)
        r.add_post("/api/bio/register", self.bio_register)
        r.add_post("/api/bio/disable", self.bio_disable)
        r.add_post("/api/bio/options", self.bio_options)
        r.add_post("/api/bio/unlock", self.bio_unlock)
        r.add_get("/api/meta", self.meta)
        r.add_get("/api/transfers", self.transfers)
        r.add_post("/api/transfers", self.create)
        r.add_post("/api/checks/analyze", self.analyze)
        r.add_get("/api/transfers/{id:\\d+}", self.transfer)
        r.add_get("/api/transfers/{id:\\d+}/check", self.get_check)
        r.add_post("/api/transfers/{id:\\d+}/check", self.upload_check)
        r.add_post("/api/transfers/{id:\\d+}/{action}", self.action)
        r.add_get("/api/cash", self.cash)
        r.add_post("/api/cash", self.cash_op)
        r.add_post("/api/payments/{id:\\d+}/{action}", self.payment_act)
        r.add_post("/api/cash/requests/{id:\\d+}/{action}", self.cash_req)
        r.add_get("/api/report", self.report)
        r.add_get("/api/users", self.users)
        r.add_post("/api/users", self.user_save)
        r.add_delete("/api/users/{id:-?\\d+}", self.user_remove)
        r.add_get("/api/export.csv", self.export)
        return app


async def start(ctx):
    if len(PANEL_PASSWORD) < 8:
        logging.error("PANEL_PASSWORD слишком короткий (нужно минимум 8 символов) — панель не запущена")
        return
    runner = web.AppRunner(Panel(ctx).app())
    await runner.setup()
    await web.TCPSite(runner, PANEL_HOST, PANEL_PORT).start()
    logging.info("Веб-панель: http://%s:%s", PANEL_HOST, PANEL_PORT)
