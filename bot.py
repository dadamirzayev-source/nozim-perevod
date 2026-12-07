"""Telegram-бот для учёта денежных переводов.

Роли:
  НОЗИМ (админ)  — может всё.
  Отправитель    — создаёт переводы, видит свои, пишет комментарии и ставит напоминания.
  Раздатчик      — видит невыданные переводы (с кодом), отмечает «Выдано», пишет комментарии.
"""
import asyncio
import csv
import html
import io
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BufferedInputFile, FSInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup)

from db import (DB, EDITABLE_FIELDS, ROLE_ADMIN, ROLE_CASHIER, ROLE_SENDER,
                ST_CANCELLED, ST_ISSUED, ST_PENDING, now_utc, parse_iso)


from common import *  # noqa: F401,F403  (настройки и форматирование)
from common import export_csv
import excel
import checks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
db = DB(DB_PATH)
router = Router()
bot: Bot  # создаётся в main()

h = html.escape


# ======================= доступ =======================
def me(user_id):
    return db.get_user(user_id)


def can_view(u, t) -> bool:
    if not u or not t:
        return False
    if u["role"] in (ROLE_ADMIN, ROLE_CASHIER):
        return True
    return t["creator_id"] == u["tg_id"]


def is_admin(u) -> bool:
    return bool(u) and u["role"] == ROLE_ADMIN


def can_edit(u, t) -> bool:
    """Изменять перевод: НОЗИМ — любой невыданный; раздатчик — только СВОЙ и ещё НЕ выданный."""
    if not u or not t or t["status"] == ST_ISSUED:
        return False
    if is_admin(u):
        return True
    return u["role"] == ROLE_CASHIER and t["creator_id"] == u["tg_id"] and t["status"] == ST_PENDING


# ======================= клавиатуры =======================
B_NEW = "➕ Новый перевод"
B_PENDING = "⏳ Невыданные"
B_ALL = "📋 Все переводы"
B_MINE = "📋 Мои переводы"
B_SEARCH = "🔎 Поиск"
B_CASH = "💰 Касса"
B_REPORT = "📊 Отчёт"
B_USERS = "👥 Пользователи"
B_SETTLE = "🤝 Расчёты"
B_APP = "📱 Приложение"
B_XLS = "📥 Выдачи в Excel"
B_SETTLE_ME = "🤝 Расчёт с НОЗИМом"
B_CANCEL = "🚫 Отмена"
B_SKIP = "Пропустить"
MENU_BUTTONS = {B_NEW, B_PENDING, B_ALL, B_MINE, B_SEARCH, B_CASH, B_REPORT, B_USERS, B_SETTLE, B_SETTLE_ME, B_APP, B_XLS}


def menu_kb(u):
    r = u["role"]
    if r == ROLE_ADMIN:
        rows = [[B_NEW, B_PENDING], [B_ALL, B_SEARCH], [B_CASH, B_REPORT], [B_SETTLE, B_XLS], [B_USERS, B_APP]]
    elif r == ROLE_SENDER:
        rows = [[B_NEW, B_MINE], [B_PENDING, B_SEARCH], [B_REPORT, B_SETTLE_ME]]
    else:
        rows = [[B_NEW, B_PENDING], [B_MINE, B_SEARCH], [B_CASH, B_REPORT], [B_XLS]]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=x) for x in row] for row in rows], resize_keyboard=True)


def input_kb(*extra):
    rows = [[KeyboardButton(text=x)] for x in extra] + [[KeyboardButton(text=B_CANCEL)]]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def ib(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def card_text(t) -> str:
    lines = [
        f"📄 <b>Перевод №{t['id']}</b> — {STATUS[t['status']]}",
        f"🔐 Код: <b><code>{t['code']}</code></b>",
        f"💵 Сумма: <b>{money(t['amount_usd'], t['amount_uzs'])}</b>",
        "",
        f"👤 Отправитель: {h(t['sender_name'])}" + (f", {h(t['sender_phone'])}" if t["sender_phone"] else ""),
        f"🎯 Получатель: <b>{h(t['recipient_name'])}</b>, {h(t['recipient_phone'])}",
        "",
        f"✍️ Создал: {h(db.user_name(t['creator_id']))}, {local(t['created_at'])}",
    ]
    if t["status"] == ST_ISSUED:
        src = "из кассы" if db.issued_from_cash(t["id"]) else "лично, не из кассы"
        lines.append(f"✅ Выдал: {h(db.user_name(t['issued_by']))} ({src}), {local(t['issued_at'])}")
        lines.append("🔒 Перевод выдан — изменить, отменить или удалить его нельзя.")
    cr = db.check_result(t)
    if cr:
        verdict = {"suspicious": "⚠️ <b>подозрительный</b>", "attention": "🟡 есть замечания",
                   "ok": "✅ замечаний нет"}.get(cr.get("verdict"), "")
        lines.append(f"🧾 Чек: {'есть' if t['check_file_id'] else 'нет'} — {verdict}")
        for f in cr.get("flags", [])[:4]:
            lines.append(f"   {({'high': '🔴', 'mid': '🟠', 'low': '🟡'})[f['level']]} {h(f['text'])}")
    else:
        lines.append(f"🧾 Чек: {'есть' if t['check_file_id'] else 'нет'}")
    if t["received_by"]:
        lines.append(f"💰 Поступление денег подтвердил: {h(db.user_name(t['received_by']))}, {local(t['received_at'])}")
    cc = db.comment_count(t["id"])
    if cc:
        last = db.comments(t["id"])[-1]
        lines.append(f"💬 Комментариев: {cc}. Последний ({h(db.user_name(last['author_id']))}): "
                     f"<i>{h(last['text'][:120])}</i>")
    rems = db.reminders_for(t["id"])
    if rems:
        lines.append(f"⏰ Напоминаний: {len(rems)} (ближайшее {local(rems[0]['remind_at'])})")
    return "\n".join(lines)


def card_kb(t, u):
    tid, st = t["id"], t["status"]
    rows = []
    if st == ST_PENDING and u["role"] in (ROLE_ADMIN, ROLE_CASHIER):
        rows.append([ib("✅ Выдано", f"iss:{tid}")])
    rows.append([ib(f"💬 Комментарии ({db.comment_count(tid)})", f"coms:{tid}"),
                 ib("✍️ Написать", f"com:{tid}")])
    second = [ib("⏰ Напоминание", f"rem:{tid}")]
    if t["check_file_id"]:
        second.append(ib("🧾 Чек", f"chk:{tid}"))
    rows.append(second)
    if not is_admin(u) and can_edit(u, t):
        rows.append([ib("✏️ Изменить мой перевод", f"edit:{tid}")])
    if is_admin(u):
        if st == ST_ISSUED:
            rows.append([ib("📜 История", f"hist:{tid}")])
        else:
            rows.append([ib("✏️ Изменить", f"edit:{tid}"), ib("📜 История", f"hist:{tid}")])
        if st == ST_PENDING:
            rows.append([ib("❌ Отменить перевод", f"cnl:{tid}"), ib("🗑 Удалить", f"del:{tid}")])
        elif st == ST_CANCELLED:
            rows.append([ib("♻️ Восстановить", f"rst:{tid}"), ib("🗑 Удалить", f"del:{tid}")])
    rows.append([ib("🔄 Обновить", f"tb:{tid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def list_line(t):
    """Строка списка: номер, отправитель → получатель (телефон), сумма."""
    return (f"{STATUS_ICON[t['status']]} <b>№{t['id']}</b> · <b>{money(t['amount_usd'], t['amount_uzs'])}</b>"
            f" · 🔐 <b>*{t['code']}*</b>\n"
            f"👤 {h(t['sender_name'])} → 🎯 {h(t['recipient_name'])}, {h(t['recipient_phone'])}")


def list_kb(rows, kind, offset, total):
    kb = [[ib(f"{STATUS_ICON[t['status']]} №{t['id']} {t['sender_name'][:12]} → {t['recipient_name'][:12]} · "
              f"{money(t['amount_usd'], t['amount_uzs'])}", f"t:{t['id']}")] for t in rows]
    nav = []
    if offset > 0:
        nav.append(ib("⬅️ Назад", f"ls:{kind}:{max(0, offset - PAGE)}"))
    if offset + PAGE < total:
        nav.append(ib("Вперёд ➡️", f"ls:{kind}:{offset + PAGE}"))
    if nav:
        kb.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=kb)


# ======================= уведомления =======================
async def send(chat_id, text, kb=None) -> bool:
    try:
        await bot.send_message(chat_id, text, reply_markup=kb)
        return True
    except Exception as e:  # пользователь не запускал бота, заблокировал и т.п.
        logging.warning("Не удалось отправить %s: %s", chat_id, e)
        return False


async def notify(user_ids, text, tid=None, exclude=None):
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib("Открыть", f"t:{tid}")]]) if tid else None
    for uid in set(user_ids):
        if uid and uid != exclude:
            await send(uid, text, kb)


async def journal(text):
    """Пишет событие в канал-журнал (без секретного кода)."""
    if LOG_CHANNEL_ID:
        await send(LOG_CHANNEL_ID, text)


def cashier_ids():
    return [u["tg_id"] for u in db.users(ROLE_CASHIER)]


def short(t):
    return (f"№{t['id']}: {h(t['sender_name'])} → <b>{h(t['recipient_name'])}</b>, "
            f"{money(t['amount_usd'], t['amount_uzs'])}")


# ======================= общие команды =======================
@router.message(CommandStart())
@router.message(Command("menu"))
async def start(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u:
        await m.answer(f"Вы не зарегистрированы.\nВаш ID: <code>{m.from_user.id}</code>\n"
                       f"Отправьте этот номер {h(ADMIN_NAME)}у, чтобы он вас добавил.")
        return
    await m.answer(f"Здравствуйте, {h(u['name'])}! Роль: {ROLE_NAMES[u['role']]}.",
                   reply_markup=menu_kb(u))


@router.message(Command("newpass", "parol", "password"))
async def cmd_newpass(m: Message, state: FSMContext):
    """Новый пароль приложения прямо из бота: /newpass"""
    await state.clear()
    if not is_admin(me(m.from_user.id)):
        return await m.answer("Эта команда только для НОЗИМа.")
    await m.answer("Создать новый пароль приложения? Старый перестанет работать, все телефоны выйдут из приложения.",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib("Да, создать", "app:newpwok"), ib("Нет", "app:no")]]))


@router.message(Command("id"))
async def my_id(m: Message):
    await m.answer(f"Ваш ID: <code>{m.from_user.id}</code>")


@router.message(F.text == B_CANCEL)
async def cancel_input(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if u:
        await m.answer("Отменено.", reply_markup=menu_kb(u))


@router.message(F.text.in_(MENU_BUTTONS))
async def menu_dispatch(m: Message, state: FSMContext):
    """Кнопки меню работают всегда, даже посреди ввода — ввод при этом сбрасывается."""
    await state.clear()
    await MENU_FUNCS[m.text](m, state)


# ======================= списки и карточки =======================
async def show_list(target, u, kind, offset=0, edit=False):
    if kind == "p":
        creator = u["tg_id"] if u["role"] == ROLE_SENDER else None
        rows = db.list_transfers(ST_PENDING, creator, PAGE, offset, oldest_first=True)  # новые — внизу
        total = db.count_transfers(ST_PENDING, creator)
        title = "⏳ Невыданные переводы" + (" (ваши)" if creator else "")
    elif kind == "m":
        rows = db.list_transfers(None, u["tg_id"], PAGE, offset)
        total = db.count_transfers(None, u["tg_id"])
        title = "📋 Мои переводы"
    else:
        if not is_admin(u):
            return
        rows = db.list_transfers(None, None, PAGE, offset)
        total = db.count_transfers()
        title = "📋 Все переводы"
    if not total:
        text = f"{title}: пусто."
        kb = None
    else:
        text = f"<b>{title}: {total} шт.</b>"
        if kind == "p":
            p = db.stats(creator_id=u["tg_id"] if u["role"] == ROLE_SENDER else None)["pending"]
            text += f"\nОбщая сумма: <b>{money(p['usd'], p['uzs'])}</b>"
        text += "\n\n" + "\n\n".join(list_line(t) for t in rows)
        text += "\n\nНажмите на перевод ниже, чтобы открыть."
        kb = list_kb(rows, kind, offset, total)
    if edit:
        try:
            await target.edit_text(text, reply_markup=kb)
        except Exception:
            pass
    else:
        await target.answer(text, reply_markup=kb)


async def m_pending(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if u:
        await show_list(m, u, "p")


async def m_all(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if is_admin(u):
        await show_list(m, u, "a")


async def m_mine(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if u:
        await show_list(m, u, "m")


@router.callback_query(F.data.startswith("ls:"))
async def cb_list(c: CallbackQuery):
    u = me(c.from_user.id)
    if not u:
        return await c.answer()
    _, kind, off = c.data.split(":")
    await show_list(c.message, u, kind, int(off), edit=True)
    await c.answer()


async def open_card(c_or_m, tid, edit=False):
    uid = c_or_m.from_user.id
    u, t = me(uid), db.get_transfer(tid)
    target = c_or_m.message if isinstance(c_or_m, CallbackQuery) else c_or_m
    if not t:
        await target.answer("Перевод не найден (возможно, удалён).")
        return
    if not can_view(u, t):
        await target.answer("Нет доступа к этому переводу.")
        return
    if edit:
        try:
            await target.edit_text(card_text(t), reply_markup=card_kb(t, u))
            return
        except Exception:
            pass
    await target.answer(card_text(t), reply_markup=card_kb(t, u))


@router.callback_query(F.data.startswith("t:"))
async def cb_card(c: CallbackQuery):
    """Открыть карточку новым сообщением (из списка или уведомления)."""
    await open_card(c, int(c.data[2:]))
    await c.answer()


@router.callback_query(F.data.startswith("tb:"))
async def cb_card_back(c: CallbackQuery):
    """Вернуться к карточке / обновить её в том же сообщении."""
    await open_card(c, int(c.data[3:]), edit=True)
    await c.answer()


@router.callback_query(F.data.startswith("chk:"))
async def cb_check(c: CallbackQuery):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[4:]))
    if not can_view(u, t) or not t["check_file_id"]:
        return await c.answer("Нет чека")
    fid = t["check_file_id"]
    cap = f"🧾 Чек перевода №{t['id']}"
    if fid.startswith("local:"):
        path = fid[6:]
        if not os.path.exists(path):
            return await c.answer("Файл чека не найден", show_alert=True)
        if path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            await c.message.answer_photo(FSInputFile(path), caption=cap)
        else:
            await c.message.answer_document(FSInputFile(path), caption=cap)
    elif fid.startswith("doc:"):
        await c.message.answer_document(fid[4:], caption=cap)
    else:
        await c.message.answer_photo(fid, caption=cap)
    await c.answer()


# ======================= создание перевода =======================
class Create(StatesGroup):
    s_name = State()
    s_phone = State()
    check = State()
    usd = State()
    uzs = State()
    r_name = State()
    r_phone = State()
    comment = State()
    confirm = State()


async def new_transfer(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_SENDER, ROLE_CASHIER):
        return
    await state.set_state(Create.s_name)
    await m.answer("1/6. Имя <b>отправителя</b>:", reply_markup=input_kb())


@router.message(Create.s_name, F.text)
async def c_s_name(m: Message, state: FSMContext):
    # телефон отправителя не нужен — только имя
    await state.update_data(sender_name=m.text.strip(), sender_phone="")
    await state.set_state(Create.check)
    await m.answer("2/6. Отправьте <b>фото чека</b> (или файл). Нет чека — нажмите «Пропустить».",
                   reply_markup=input_kb(B_SKIP))


@router.message(Create.s_phone, F.text)
async def c_s_phone(m: Message, state: FSMContext):
    await state.update_data(sender_phone=m.text.strip())
    await state.set_state(Create.check)
    await m.answer("3/8. Отправьте <b>фото чека</b> (или файл). Нет чека — нажмите «Пропустить».",
                   reply_markup=input_kb(B_SKIP))


def file_id_of(m: Message):
    if m.photo:
        return m.photo[-1].file_id
    if m.document:
        return "doc:" + m.document.file_id
    return None


@router.message(Create.check)
async def c_check(m: Message, state: FSMContext):
    fid = file_id_of(m)
    if not fid and m.text != B_SKIP:
        await m.answer("Отправьте фото/файл чека или нажмите «Пропустить».")
        return
    await state.update_data(check_file_id=fid)
    await state.set_state(Create.usd)
    await m.answer("3/6. Сумма выдачи в <b>долларах (USD)</b>:", reply_markup=input_kb())


@router.message(Create.usd, F.text)
async def c_usd(m: Message, state: FSMContext):
    v = parse_amount(m.text)
    if not v:
        await m.answer("Введите сумму в долларах больше нуля, например 500.")
        return
    # переводы только в долларах — сумы больше не спрашиваем
    await state.update_data(amount_usd=v, amount_uzs=0)
    await state.set_state(Create.r_name)
    await m.answer("4/6. Имя <b>получателя</b>:", reply_markup=input_kb())


@router.message(Create.uzs, F.text)
async def c_uzs(m: Message, state: FSMContext):
    v = parse_amount(m.text)
    if v is None:
        await m.answer("Введите число, например 1 200 000 или 0.")
        return
    d = await state.get_data()
    if v == 0 and d["amount_usd"] == 0:
        await m.answer("Обе суммы равны нулю. Введите сумму в сумах (или нажмите «Отмена» и начните заново).")
        return
    await state.update_data(amount_uzs=int(round(v)))
    await state.set_state(Create.r_name)
    await m.answer("5/7. Имя <b>получателя</b>:", reply_markup=input_kb())


@router.message(Create.r_name, F.text)
async def c_r_name(m: Message, state: FSMContext):
    await state.update_data(recipient_name=m.text.strip())
    await state.set_state(Create.r_phone)
    await m.answer("5/6. Телефон получателя:")


@router.message(Create.r_phone, F.text)
async def c_r_phone(m: Message, state: FSMContext):
    await state.update_data(recipient_phone=m.text.strip())
    await state.set_state(Create.comment)
    await m.answer("6/6. Комментарий к переводу (или «Пропустить»):", reply_markup=input_kb(B_SKIP))


@router.message(Create.comment, F.text)
async def c_comment(m: Message, state: FSMContext):
    await state.update_data(comment="" if m.text == B_SKIP else m.text.strip())
    d = await state.get_data()
    wait = await m.answer("🔎 Проверяю чек…")
    cr = await analyze_check(d["check_file_id"], d["amount_usd"], d["amount_uzs"])
    await state.update_data(check_result=cr)
    await state.set_state(Create.confirm)
    try:
        await wait.delete()
    except Exception:
        pass
    text = (
        "Проверьте перевод:\n\n"
        f"👤 Отправитель: {h(d['sender_name'])}\n"
        f"💵 Сумма: <b>{money(d['amount_usd'], d['amount_uzs'])}</b>\n"
        f"🎯 Получатель: {h(d['recipient_name'])}, {h(d['recipient_phone'])}\n"
        + (f"💬 Комментарий: {h(d['comment'])}\n" if d["comment"] else "")
        + "\n" + "\n".join(h(x) for x in checks.summary_lines(cr))
        + "\n\n<b>Проверьте в своём банке, что деньги поступили.</b> "
          "Перевод создаётся только после вашего подтверждения."
    )
    ok_text = ("⚠️ Я проверил банк: деньги поступили — создать" if cr["verdict"] == "suspicious"
               else "💰 Деньги поступили — создать перевод")
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib(ok_text, "cr:ok")], [ib("🚫 Деньги не поступили / отмена", "cr:no")]])
    await m.answer(text, reply_markup=kb)


async def _file_bytes(fid):
    """Скачать чек: из Telegram или с диска (если загружен через приложение)."""
    if fid.startswith("local:"):
        with open(fid[6:], "rb") as f:
            return f.read(), fid[6:]
    real = fid[4:] if fid.startswith("doc:") else fid
    f = await bot.get_file(real)
    buf = await bot.download(real, destination=io.BytesIO())
    return buf.getvalue(), f.file_path or "check.jpg"


async def analyze_check(fid, usd, uzs, exclude_tid=None):
    if not fid:
        return {"verdict": "attention", "flags": [{"level": "low", "text": "Чек не приложен"}], "info": {}}
    try:
        data, name = await _file_bytes(fid)
        snap = checks.Snapshot(db, exclude_tid)
        return await asyncio.to_thread(checks.analyze, data, name, usd, uzs, snap, exclude_tid)
    except Exception as e:
        logging.exception("check analyze: %s", e)
        return {"verdict": "attention", "flags": [{"level": "low", "text": "Не удалось проверить чек автоматически"}],
                "info": {}}


@router.callback_query(F.data.startswith("cr:"))
async def c_confirm(c: CallbackQuery, state: FSMContext):
    u = me(c.from_user.id)
    if await state.get_state() != Create.confirm.state or not u:
        return await c.answer("Устарело")
    d = await state.get_data()
    await state.clear()
    if c.data == "cr:no":
        await c.message.edit_text("Создание отменено: поступление денег не подтверждено.")
        await c.message.answer("Меню:", reply_markup=menu_kb(u))
        return await c.answer()
    cr = d.get("check_result") or {}
    tid = db.create_transfer(u["tg_id"], d["sender_name"], d["sender_phone"], d["check_file_id"],
                             d["amount_usd"], d["amount_uzs"], d["recipient_name"], d["recipient_phone"],
                             check_result=cr)
    if d.get("comment"):
        db.add_comment(tid, u["tg_id"], d["comment"])
    t = db.get_transfer(tid)
    await c.message.edit_text("✅ Поступление подтверждено, перевод создан.")
    await c.message.answer(card_text(t), reply_markup=card_kb(t, u))
    await c.message.answer(
        f"Секретный код для клиента: <b><code>{t['code']}</code></b>", reply_markup=menu_kb(u))
    warn = ""
    if cr.get("verdict") == "suspicious":
        warn = "\n\n" + "\n".join(h(x) for x in checks.summary_lines(cr)) + \
               f"\n(создатель подтвердил, что деньги поступили)"
    await notify([ADMIN_ID] + cashier_ids(),
                 f"🆕 Новый перевод от {h(u['name'])}\n{short(t)}{warn}", tid, exclude=u["tg_id"])
    if warn and u["tg_id"] != ADMIN_ID:
        pass  # НОЗИМ уже получил уведомление выше вместе с причинами
    await journal(f"🆕 Создан {short(t)} ({h(u['name'])})" + (" ⚠️ чек подозрительный" if warn else ""))
    await c.answer()


# ======================= выдача =======================
@router.callback_query(F.data.startswith("iss:"))
async def cb_issue(c: CallbackQuery):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[4:]))
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER) or not t:
        return await c.answer("Нет доступа")
    kb = InlineKeyboardMarkup(inline_keyboard=[[ib("✅ Да, выдано", f"issok:{t['id']}"),
                                                ib("⬅️ Назад", f"tb:{t['id']}")]])
    note = ("\n\n💰 Сумма спишется из кассы." if u["role"] == ROLE_CASHIER
            else "\n\nℹ️ Вы выдаёте лично — касса раздатчика не изменится.")
    await c.message.edit_text(
        f"Подтвердите выдачу:\n\n{short(t)}\nПолучатель: {h(t['recipient_name'])}, "
        f"{h(t['recipient_phone'])}\nКод: <b>{t['code']}</b>{note}", reply_markup=kb)
    await c.answer()


@router.callback_query(F.data.startswith("issok:"))
async def cb_issue_ok(c: CallbackQuery):
    u = me(c.from_user.id)
    tid = int(c.data.split(":")[1])
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER):
        return await c.answer("Нет доступа")
    from_cash = u["role"] == ROLE_CASHIER   # из кассы списывает только раздатчик
    ok, err = db.issue(tid, u["tg_id"], from_cash=from_cash)
    t = db.get_transfer(tid)
    if not ok:
        if t and "не хватает" in err:
            await c.message.edit_text(
                f"⚠️ <b>Перевод №{tid} НЕ выдан.</b>\n{h(err)}\n\nПопросите {h(ADMIN_NAME)}а пополнить кассу.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib("⬅️ Назад", f"tb:{tid}")]]))
            await notify([ADMIN_ID], f"⚠️ {h(u['name'])} не может выдать перевод — в кассе не хватает денег.\n"
                                     f"{short(t)}\n{h(err)}\nПополните кассу: 💰 Касса → ➕ Пополнить.",
                         tid, exclude=u["tg_id"])
        return await c.answer(("⚠️ " + err)[:190], show_alert=True)
    await c.message.edit_text(card_text(t), reply_markup=card_kb(t, u))
    bal = db.balance()
    pend = db.stats()["pending"]
    rest = bal["USD"] - pend["usd"]          # что останется, когда выдадут все созданные переводы
    msg = f"✅ Выдан {short(t)}\nВыдал: {h(u['name'])}" + ("" if from_cash else " (лично, касса не менялась)")
    rest_s = f"−${num(-rest)}" if rest < 0 else f"${num(rest)}"
    msg += (f"\n\n💰 Останется в кассе после выдачи всех переводов: <b>{rest_s}</b>"
            f"\n⏳ Ещё не выдано: {pend['n']} шт · ${num(pend['usd'])}")
    if rest < 0:
        msg += f"\n⚠️ <b>Не хватает ${num(-rest)} — пополните кассу раздатчика.</b>"
    await notify([ADMIN_ID, t["creator_id"]], msg, tid, exclude=u["tg_id"])
    await journal(msg)
    await c.answer("✅ Выдано", show_alert=True)


# ======================= комментарии =======================
class Comment(StatesGroup):
    text = State()


@router.callback_query(F.data.startswith("coms:"))
async def cb_comments(c: CallbackQuery):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[5:]))
    if not can_view(u, t):
        return await c.answer("Нет доступа")
    cs = db.comments(t["id"])
    if not cs:
        return await c.answer("Комментариев пока нет", show_alert=True)
    text = f"💬 Комментарии к переводу №{t['id']}:\n\n" + "\n\n".join(
        f"<b>{h(db.user_name(x['author_id']))}</b> · {local(x['created_at'])}\n{h(x['text'])}" for x in cs)
    await c.message.answer(text[:4000], reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[ib("✍️ Написать", f"com:{t['id']}"), ib("📄 Перевод", f"t:{t['id']}")]]))
    await c.answer()


@router.callback_query(F.data.startswith("com:"))
async def cb_comment(c: CallbackQuery, state: FSMContext):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[4:]))
    if not can_view(u, t):
        return await c.answer("Нет доступа")
    await state.set_state(Comment.text)
    await state.update_data(tid=t["id"])
    await c.message.answer(f"Напишите комментарий к переводу №{t['id']}:", reply_markup=input_kb())
    await c.answer()


@router.message(Comment.text, F.text)
async def comment_text(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    tid = (await state.get_data())["tid"]
    await state.clear()
    t = db.get_transfer(tid)
    if not can_view(u, t):
        return
    db.add_comment(tid, u["tg_id"], m.text.strip())
    await m.answer("💬 Комментарий сохранён.", reply_markup=menu_kb(u))
    await notify([ADMIN_ID, t["creator_id"]] + cashier_ids(),
                 f"💬 {h(u['name'])} → перевод №{tid}:\n{h(m.text.strip())}", tid, exclude=u["tg_id"])
    await journal(f"💬 {h(u['name'])} → №{tid}: {h(m.text.strip()[:300])}")


# ======================= напоминания =======================
class Remind(StatesGroup):
    when = State()
    text = State()


@router.callback_query(F.data.startswith("rem:"))
async def cb_remind(c: CallbackQuery, state: FSMContext):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[4:]))
    if not can_view(u, t):
        return await c.answer("Нет доступа")
    await state.set_state(Remind.when)
    await state.update_data(tid=t["id"])
    await c.message.answer(
        f"⏰ Когда напомнить о переводе №{t['id']}?\n"
        "Примеры: <code>30м</code>, <code>2ч</code>, <code>1д</code>, <code>18:30</code>, "
        "<code>05.12 10:00</code>", reply_markup=input_kb("1ч", "Завтра 10:00"))
    await c.answer()


@router.message(Remind.when, F.text)
async def remind_when(m: Message, state: FSMContext):
    txt = m.text.strip()
    if txt.lower().startswith("завтра"):
        tm = txt.split()[-1] if len(txt.split()) > 1 else "10:00"
        tomorrow = datetime.now(TZ) + timedelta(days=1)
        txt = f"{tomorrow:%d.%m.%Y} {tm}"
    when = parse_when(txt)
    if not when or when <= now_utc():
        await m.answer("Не понял время. Примеры: 30м, 2ч, 1д, 18:30, 05.12 10:00")
        return
    await state.update_data(when=when.isoformat())
    await state.set_state(Remind.text)
    await m.answer(f"Напомню {when.astimezone(TZ):%d.%m.%Y %H:%M}. Текст напоминания:",
                   reply_markup=input_kb(B_SKIP))


@router.message(Remind.text, F.text)
async def remind_text(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    d = await state.get_data()
    await state.clear()
    text = "Проверить перевод" if m.text == B_SKIP else m.text.strip()
    when = datetime.fromisoformat(d["when"])
    db.add_reminder(d["tid"], u["tg_id"], when, text)
    await m.answer(f"⏰ Напоминание сохранено на {when.astimezone(TZ):%d.%m.%Y %H:%M}.",
                   reply_markup=menu_kb(u))


async def reminder_loop():
    while True:
        try:
            for r in db.due_reminders():
                t = db.get_transfer(r["transfer_id"])
                info = short(t) + f"\n{STATUS[t['status']]}" if t else f"№{r['transfer_id']} (удалён)"
                await notify([r["user_id"]], f"⏰ <b>Напоминание</b>\n{h(r['text'])}\n\n{info}",
                             r["transfer_id"] if t else None)
                db.mark_reminder_sent(r["id"])
        except Exception as e:
            logging.exception("reminder loop: %s", e)
        await asyncio.sleep(20)


# ======================= операции админа над переводом =======================
class Edit(StatesGroup):
    value = State()


@router.callback_query(F.data.startswith("edit:"))
async def cb_edit(c: CallbackQuery):
    u, t = me(c.from_user.id), db.get_transfer(int(c.data[5:]))
    if not t:
        return await c.answer("Перевод не найден")
    if t["status"] == ST_ISSUED:
        return await c.answer("🔒 Перевод выдан — изменять нельзя", show_alert=True)
    if not can_edit(u, t):
        return await c.answer("Изменять можно только свой невыданный перевод", show_alert=True)
    tid = t["id"]
    fields = {f: l for f, l in EDITABLE_FIELDS.items() if f != "amount_uzs"}   # переводы только в долларах
    rows = [[ib(label, f"ef:{tid}:{f}")] for f, label in fields.items()]
    extra = [ib("🧾 Заменить чек", f"ef:{tid}:check")]
    if is_admin(u):
        extra.append(ib("🔐 Новый код", f"ef:{tid}:code"))
    rows.append(extra)
    rows.append([ib("⬅️ Назад", f"tb:{tid}")])
    await c.message.edit_text(f"Что изменить в переводе №{tid}?",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@router.callback_query(F.data.startswith("ef:"))
async def cb_edit_field(c: CallbackQuery, state: FSMContext):
    u = me(c.from_user.id)
    _, tid, field = c.data.split(":")
    tid = int(tid)
    t = db.get_transfer(tid)
    if t and t["status"] == ST_ISSUED:
        return await c.answer("🔒 Перевод выдан — изменять нельзя", show_alert=True)
    if not can_edit(u, t) or (field == "code" and not is_admin(u)) or field == "amount_uzs":
        return await c.answer("Нет прав на это изменение", show_alert=True)
    if field == "code":
        code = db.regenerate_code(tid, u["tg_id"])
        await c.message.answer(f"🔐 Новый код для №{tid}: <b><code>{code}</code></b>")
        await notify(cashier_ids() + [db.get_transfer(tid)["creator_id"]],
                     f"🔐 У перевода №{tid} новый секретный код: <b>{code}</b>", tid, exclude=u["tg_id"])
        await open_card(c, tid)
        return await c.answer()
    await state.set_state(Edit.value)
    await state.update_data(tid=tid, field=field)
    label = "фото/файл нового чека" if field == "check" else f"новое значение «{EDITABLE_FIELDS[field]}»"
    await c.message.answer(f"Отправьте {label}:", reply_markup=input_kb())
    await c.answer()


@router.message(Edit.value)
async def edit_value(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    d = await state.get_data()
    tid, field = d["tid"], d["field"]
    t_now = db.get_transfer(tid)
    if not t_now or t_now["status"] == ST_ISSUED:
        await state.clear()
        return await m.answer("🔒 Перевод выдан — изменять нельзя.", reply_markup=menu_kb(u))
    if not can_edit(u, t_now):
        await state.clear()
        return await m.answer("Нет прав на изменение этого перевода.", reply_markup=menu_kb(u))
    if field == "check":
        fid = file_id_of(m)
        if not fid:
            return await m.answer("Отправьте фото или файл.")
        field, value = "check_file_id", fid
    elif field in ("amount_usd", "amount_uzs"):
        value = parse_amount(m.text or "")
        if value is None:
            return await m.answer("Введите число.")
        if field == "amount_uzs":
            value = int(round(value))
    else:
        if not m.text:
            return await m.answer("Введите текст.")
        value = m.text.strip()
    await state.clear()
    try:
        db.update_field(tid, field, value, u["tg_id"])
    except ValueError as e:
        return await m.answer("⚠️ " + h(str(e)), reply_markup=menu_kb(u))
    if field in ("check_file_id", "amount_usd", "amount_uzs"):
        t0 = db.get_transfer(tid)
        if t0["check_file_id"]:
            cr = await analyze_check(t0["check_file_id"], t0["amount_usd"], t0["amount_uzs"], exclude_tid=tid)
            db.set_check_result(tid, cr)
            await m.answer("\n".join(h(x) for x in checks.summary_lines(cr)))
    await m.answer("✏️ Изменено.", reply_markup=menu_kb(u))
    t = db.get_transfer(tid)
    await m.answer(card_text(t), reply_markup=card_kb(t, u))
    label = "чек" if field == "check_file_id" else EDITABLE_FIELDS.get(field, field)
    shown = "новое фото" if field == "check_file_id" else (money(value, 0) if field == "amount_usd" else h(str(value)))
    if not is_admin(u):
        await notify([ADMIN_ID], f"✏️ {h(u['name'])} изменил свой перевод №{tid}: {label} → {shown}", tid)
    await journal(f"✏️ {h(u['name'])} изменил перевод №{tid}: {label} → {shown}")


def confirm_kb(action, tid):
    return InlineKeyboardMarkup(inline_keyboard=[[ib("Да", f"{action}ok:{tid}"), ib("Нет", f"tb:{tid}")]])


CONFIRM_Q = {
    "cnl": "Отменить перевод №{}? Он уйдёт из списка невыданных.",
    "del": "Удалить перевод №{} навсегда? Это действие не отменить.",
    "undo": "Отменить выдачу перевода №{}? Перевод снова станет «не выдан» (если выдавали из кассы — сумма вернётся в кассу).",
    "rst": "Восстановить перевод №{}?",
}


@router.callback_query(F.data.regexp(r"^(cnl|del|undo|rst):\d+$"))
async def cb_ask(c: CallbackQuery):
    u = me(c.from_user.id)
    if not is_admin(u):
        return await c.answer("Только для админа")
    action, tid = c.data.split(":")
    await c.message.edit_text(CONFIRM_Q[action].format(tid), reply_markup=confirm_kb(action, tid))
    await c.answer()


@router.callback_query(F.data.regexp(r"^(cnl|del|undo|rst)ok:\d+$"))
async def cb_do(c: CallbackQuery):
    u = me(c.from_user.id)
    if not is_admin(u):
        return await c.answer("Только для админа")
    action, tid = c.data.split(":")
    action, tid = action[:-2], int(tid)
    t = db.get_transfer(tid)
    fn = {"cnl": db.cancel, "del": db.delete, "undo": db.undo_issue, "rst": db.restore}[action]
    if not t or not fn(tid, u["tg_id"]):
        return await c.answer("Не получилось: статус перевода не подходит.", show_alert=True)
    names = {"cnl": "❌ Отменён", "del": "🗑 Удалён", "undo": "↩️ Отменена выдача", "rst": "♻️ Восстановлен"}
    msg = f"{names[action]} {short(t)}"
    await journal(msg + f" ({h(u['name'])})")
    await notify([t["creator_id"]] + (cashier_ids() if action != "del" else []), msg,
                 tid if action != "del" else None, exclude=u["tg_id"])
    if action == "del":
        await c.message.edit_text(msg)
    else:
        await open_card(c, tid, edit=True)
    await c.answer("Готово")


@router.callback_query(F.data.startswith("hist:"))
async def cb_hist(c: CallbackQuery):
    u = me(c.from_user.id)
    if not is_admin(u):
        return await c.answer("Только для админа")
    tid = int(c.data[5:])
    rows = db.audit_for(tid)
    acts = {"create": "создал", "issue": "выдал", "undo_issue": "отменил выдачу", "cancel": "отменил",
            "restore": "восстановил", "edit": "изменил", "comment": "комментарий",
            "reminder": "напоминание", "new_code": "новый код"}
    text = f"📜 История перевода №{tid}:\n\n" + "\n".join(
        f"{local(r['created_at'])} · <b>{h(db.user_name(r['user_id']))}</b> — "
        f"{acts.get(r['action'], r['action'])}: {h(r['details'] or '')}" for r in rows)
    await c.message.answer(text[:4000])
    await c.answer()


# ======================= поиск =======================
class Search(StatesGroup):
    q = State()


async def m_search(m: Message, state: FSMContext):
    await state.clear()
    if not me(m.from_user.id):
        return
    await state.set_state(Search.q)
    await m.answer("Введите номер перевода, код, телефон или имя:", reply_markup=input_kb())


@router.message(Search.q, F.text)
async def search_q(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    await state.clear()
    rows = db.search(m.text, creator_id=u["tg_id"] if u["role"] == ROLE_SENDER else None, limit=PAGE)
    await m.answer(f"Найдено: {len(rows)}", reply_markup=menu_kb(u))
    if rows:
        await m.answer("\n\n".join(list_line(t) for t in rows)[:3900], reply_markup=list_kb(rows, "s", 0, len(rows)))


# ======================= касса =======================
class Cash(StatesGroup):
    amount = State()
    note = State()


def _uzs_tail(v):
    """Сумы показываем только если остались старые данные в сумах (касса теперь в долларах)."""
    return f" | {num(v)} сум" if abs(v or 0) > 1e-9 else ""


def cash_text():
    bal = db.balance()
    pend = db.stats()["pending"]
    pc = db.pending_cash()
    rest_usd = bal["USD"] - pend["usd"]
    rest_uzs = bal["UZS"] - pend["uzs"]
    warn = ""
    if rest_usd < 0 or rest_uzs < 0:
        warn = "\n⚠️ <b>Денег в кассе не хватит на все невыданные переводы!</b>"
    wait = (f"\n⏳ Ждут подтверждения: {pc['n']} шт ({'+' if pc['USD'] >= 0 else ''}${num(pc['USD'])}"
            f"{_uzs_tail(pc['UZS'])}) — в остаток ещё не входят") if pc["n"] else ""
    return (f"💰 <b>Касса раздатчика</b>\n\nОстаток: <b>${num(bal['USD'])}</b>{_uzs_tail(bal['UZS'])}{wait}\n"
            f"Не выдано переводов: {pend['n']} шт · {money(pend['usd'], pend['uzs'])}\n"
            f"Останется после выдачи всех: ${num(rest_usd)}{_uzs_tail(rest_uzs)}{warn}")


def _amt(cur, v):
    return f"${num(v)}" if cur == "USD" else f"{num(v)} сум"


def req_text(r):
    kind = "➕ Приход в кассу" if r["kind"] == "deposit" else "➖ Расход из кассы"
    return (f"{kind} #{r['id']}: <b>{_amt(r['currency'], r['amount'])}</b>\n"
            f"Записал: {h(db.user_name(r['created_by']))}, {local(r['created_at'])}"
            + (f"\n💬 {h(r['note'])}" if r["note"] else ""))


def req_kb(rid):
    return InlineKeyboardMarkup(inline_keyboard=[[ib("✅ Подтвердить", f"cq:ok:{rid}"),
                                                  ib("❌ Отклонить", f"cq:no:{rid}")]])


async def m_cash(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER):
        return
    if is_admin(u):
        rows = [[ib("➕ Дать раздатчику $", "cash:dep:USD"), ib("➖ Забрать $", "cash:wd:USD")]]
    else:
        rows = [[ib("➕ Внести в кассу $", "cash:dep:USD"), ib("➖ Сдать НОЗИМу $", "cash:wd:USD")]]
    rows.append([ib("⏳ Ждут подтверждения", "cash:wait:-"), ib("📜 История", "cash:hist:-")])
    await m.answer(cash_text() + "\n\nℹ️ Любой приход или расход вступает в силу только после "
                   "подтверждения второй стороной.", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("cash:"))
async def cb_cash(c: CallbackQuery, state: FSMContext):
    u = me(c.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER):
        return await c.answer()
    _, kind, cur = c.data.split(":")
    if kind == "hist":
        kinds = {"deposit": "➕ Приход", "withdraw": "➖ Расход", "issue": "✅ Выдача",
                 "reversal": "↩️ Возврат"}
        ops = db.cash_history(40)
        text = "📜 <b>История кассы</b> (последние 40):\n\n" + ("\n".join(
            f"{local(o['created_at'])} · {kinds.get(o['kind'], o['kind'])} "
            f"{'+' if o['amount'] > 0 else ''}{num(o['amount'])} {'$' if o['currency'] == 'USD' else 'сум'}"
            f"{' · №' + str(o['transfer_id']) if o['transfer_id'] else ''}"
            f"{' · ' + h(o['note']) if o['note'] else ' · ' + h(db.user_name(o['user_id']))}"
            for o in ops) or "пусто")
        await c.message.answer(text[:4000])
        return await c.answer()
    if kind == "wait":
        reqs = db.cash_requests("pending")
        if not reqs:
            return await c.answer("Нет записей, ожидающих подтверждения", show_alert=True)
        for r in reqs[:15]:
            if db.can_decide(r, u):
                await c.message.answer(req_text(r) + "\n\n<b>Ждёт вашего подтверждения.</b>", reply_markup=req_kb(r["id"]))
            elif r["created_by"] == u["tg_id"]:
                await c.message.answer(req_text(r) + "\n\n⏳ Ждёт подтверждения второй стороны.",
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib("🗑 Отозвать", f"cq:cancel:{r['id']}")]]))
            else:
                await c.message.answer(req_text(r) + "\n\n⏳ Ждёт подтверждения.")
        return await c.answer()
    await state.set_state(Cash.amount)
    await state.update_data(kind=kind, cur=cur)
    if is_admin(u):
        what = "которую вы даёте раздатчику" if kind == "dep" else "которую забираете из кассы"
    else:
        what = "которую вносите в кассу" if kind == "dep" else "которую сдаёте НОЗИМу"
    await c.message.answer(f"Сумма {what}, в {'USD' if cur == 'USD' else 'сумах'}:", reply_markup=input_kb())
    await c.answer()


@router.message(Cash.amount, F.text)
async def cash_amount(m: Message, state: FSMContext):
    v = parse_amount(m.text)
    if not v:
        return await m.answer("Введите число больше нуля.")
    await state.update_data(amount=v)
    await state.set_state(Cash.note)
    await m.answer("Комментарий (откуда/за что деньги) или «Пропустить»:", reply_markup=input_kb(B_SKIP))


@router.message(Cash.note, F.text)
async def cash_note(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    d = await state.get_data()
    await state.clear()
    note = "" if m.text == B_SKIP else m.text.strip()
    kind = "deposit" if d["kind"] == "dep" else "withdraw"
    rid = db.create_cash_request(kind, d["cur"], d["amount"], u["tg_id"], note)
    r = db.get_cash_request(rid)
    who = "раздатчика" if is_admin(u) else f"{ADMIN_NAME}а"
    await m.answer(f"📝 Записано. {req_text(r)}\n\n⏳ Ждёт подтверждения {h(who)}. "
                   f"В кассе сумма появится только после подтверждения.", reply_markup=menu_kb(u))
    targets = cashier_ids() if is_admin(u) else [ADMIN_ID]
    for t in targets:
        if t != u["tg_id"]:
            await send(t, f"🔔 <b>Нужно ваше подтверждение</b>\n{req_text(r)}\n\n"
                          f"Подтвердите, только если сумма верная и деньги действительно получены/переданы.",
                       req_kb(rid))
    await journal(f"📝 {req_text(r)} — ждёт подтверждения")


@router.callback_query(F.data.startswith("cq:"))
async def cb_cash_req(c: CallbackQuery):
    u = me(c.from_user.id)
    _, act, rid = c.data.split(":")
    rid = int(rid)
    r = db.get_cash_request(rid)
    if not u or not r:
        return await c.answer("Запись не найдена", show_alert=True)
    if act == "cancel":
        if not db.cancel_cash_request(rid, u):
            return await c.answer("Отозвать нельзя: запись уже обработана", show_alert=True)
        await c.message.edit_text(req_text(r) + "\n\n🗑 Отозвано.")
        await journal(f"🗑 Отозвано: {req_text(r)}")
        return await c.answer("Отозвано")
    ok, err = db.decide_cash_request(rid, u, act == "ok")
    if not ok:
        return await c.answer(err, show_alert=True)
    r = db.get_cash_request(rid)
    res = "✅ Подтверждено" if act == "ok" else "❌ Отклонено"
    bal = db.balance()
    tail = f"\nОстаток кассы: <b>{money(bal['USD'], bal['UZS'])}</b>" if act == "ok" else ""
    await c.message.edit_text(f"{req_text(r)}\n\n{res}: {h(u['name'])}{tail}")
    await send(r["created_by"], f"{res}: {h(u['name'])}\n{req_text(r)}{tail}")
    await journal(f"{res} ({h(u['name'])}): {req_text(r)}{tail}")
    await c.answer(res, show_alert=True)


# ======================= расчёты отправителей с НОЗИМом =======================
class Pay(StatesGroup):
    amount = State()
    note = State()


def _m2(d):
    return f"${num(d['USD'])}{_uzs_tail(d['UZS'])}"


def settle_short(sid, since=None):
    st = db.settlement(sid, since)
    s = (f"  Отдал {h(ADMIN_NAME)}у (подтверждено, за период): {_m2(st['paid_period'])}\n"
         f"  🤝 <b>Долг перед {h(ADMIN_NAME)}ом (за всё время): {_m2(st['debt'])}</b>")
    if st["waiting"]["n"]:
        s += f"\n  ⏳ Ждут подтверждения: {_m2(st['waiting'])}"
    return s


def settle_text(sid):
    st = db.settlement(sid)
    ct = st["created_total"]
    lines = [
        f"🤝 <b>Расчёт: {h(db.user_name(sid))} ↔ {h(ADMIN_NAME)}</b> (за всё время)\n",
        f"Создал переводов: {ct['n']} шт · <b>{money(ct['usd'], ct['uzs'])}</b>",
        f"Отдал {h(ADMIN_NAME)}у (подтверждено): <b>{_m2(st['paid_total'])}</b>",
    ]
    if st["waiting"]["n"]:
        lines.append(f"⏳ Ждут подтверждения {h(ADMIN_NAME)}а: {st['waiting']['n']} шт · {_m2(st['waiting'])}")
    lines.append(f"\n<b>Долг перед {h(ADMIN_NAME)}ом: {_m2(st['debt'])}</b>")
    lines.append("ℹ️ Долг = созданные переводы − подтверждённые деньги. Отменённые переводы не считаются. "
                 "Минус — переплата.")
    return "\n".join(lines)


def pay_text(p):
    amt = f"${num(p['amount'])}" if p["currency"] == "USD" else f"{num(p['amount'])} сум"
    return (f"🤝 {h(db.user_name(p['sender_id']))} → {h(ADMIN_NAME)} #{p['id']}: <b>{amt}</b>\n"
            f"Записал: {h(db.user_name(p['created_by']))}, {local(p['created_at'])}"
            + (f"\n💬 {h(p['note'])}" if p["note"] else ""))


def settle_kb(sid, u):
    rows = []
    if not is_admin(u):
        rows.append([ib(f"➕ Отдал {ADMIN_NAME}у $", f"st:pay:{sid}:USD")])
    rows.append([ib("⏳ Ждут подтверждения", f"st:wait:{sid}"), ib("📜 Платежи", f"st:hist:{sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def m_settle(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u:
        return
    if u["role"] == ROLE_SENDER:
        return await m.answer(settle_text(u["tg_id"]), reply_markup=settle_kb(u["tg_id"], u))
    if not is_admin(u):
        return
    senders = db.users(ROLE_SENDER, active_only=False)
    if not senders:
        return await m.answer("Отправителей пока нет. Добавьте: /add_sender ID Имя")
    rows = []
    for s_ in senders:
        d = db.settlement(s_["tg_id"])["debt"]
        rows.append([ib(f"{s_['name']} · долг ${num(d['USD'])}{_uzs_tail(d['UZS'])}", f"st:open:{s_['tg_id']}")])
    await m.answer("🤝 <b>Расчёты с отправителями</b>\nВыберите отправителя:",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _settle_access(u, sid):
    return u and (is_admin(u) or (u["role"] == ROLE_SENDER and u["tg_id"] == sid))


@router.callback_query(F.data.startswith("st:"))
async def cb_settle(c: CallbackQuery, state: FSMContext):
    u = me(c.from_user.id)
    parts = c.data.split(":")
    act, sid = parts[1], int(parts[2])
    if not _settle_access(u, sid):
        return await c.answer("Нет доступа", show_alert=True)
    if act == "open":
        await c.message.answer(settle_text(sid), reply_markup=settle_kb(sid, u))
    elif act == "pay":
        if is_admin(u):
            return await c.answer("Записывает отправитель, вы подтверждаете", show_alert=True)
        await state.set_state(Pay.amount)
        await state.update_data(sid=sid, cur=parts[3])
        what = f"отданную {ADMIN_NAME}у"
        await c.message.answer(f"Сумма, {h(what)}, в {'USD' if parts[3] == 'USD' else 'сумах'}:", reply_markup=input_kb())
    elif act == "wait":
        ps = db.payments(sid, "pending")
        if not ps:
            return await c.answer("Нет записей, ожидающих подтверждения", show_alert=True)
        for p in ps[:15]:
            if db.can_decide_payment(p, u):
                await c.message.answer(pay_text(p) + "\n\n<b>Ждёт вашего подтверждения.</b>", reply_markup=pay_kb(p["id"]))
            elif p["created_by"] == u["tg_id"]:
                await c.message.answer(pay_text(p) + "\n\n⏳ Ждёт подтверждения второй стороны.",
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib("🗑 Отозвать", f"sp:cancel:{p['id']}")]]))
            else:
                await c.message.answer(pay_text(p) + "\n\n⏳ Ждёт подтверждения.")
    elif act == "hist":
        ps = db.payments(sid, None, 40)
        icons = {"confirmed": "✅", "pending": "⏳", "rejected": "❌", "cancelled": "🗑"}
        text = f"📜 <b>Платежи {h(db.user_name(sid))} → {h(ADMIN_NAME)}</b>\n\n" + ("\n".join(
            f"{icons[p['status']]} {local(p['created_at'])} · "
            f"{'$' + num(p['amount']) if p['currency'] == 'USD' else num(p['amount']) + ' сум'}"
            f"{' · ' + h(p['note']) if p['note'] else ''}" for p in ps) or "пусто")
        await c.message.answer(text[:4000])
    await c.answer()


def pay_kb(pid):
    return InlineKeyboardMarkup(inline_keyboard=[[ib("✅ Подтвердить", f"sp:ok:{pid}"), ib("❌ Отклонить", f"sp:no:{pid}")]])


@router.message(Pay.amount, F.text)
async def pay_amount(m: Message, state: FSMContext):
    v = parse_amount(m.text)
    if not v:
        return await m.answer("Введите число больше нуля.")
    await state.update_data(amount=v)
    await state.set_state(Pay.note)
    await m.answer("Комментарий (наличными, картой, за какие переводы) или «Пропустить»:", reply_markup=input_kb(B_SKIP))


@router.message(Pay.note, F.text)
async def pay_note(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    d = await state.get_data()
    await state.clear()
    if not u or u["role"] != ROLE_SENDER or u["tg_id"] != d["sid"]:
        return
    note = "" if m.text == B_SKIP else m.text.strip()
    pid = db.create_payment(d["sid"], d["cur"], d["amount"], u["tg_id"], note)
    p = db.get_payment(pid)
    other = ADMIN_ID
    await m.answer(f"📝 Записано.\n{pay_text(p)}\n\n⏳ Ждёт подтверждения: {h(db.user_name(other))}. "
                   f"В расчёте сумма учтётся только после подтверждения.", reply_markup=menu_kb(u))
    await send(other, f"🔔 <b>Нужно ваше подтверждение</b>\n{pay_text(p)}\n\n"
                      f"Подтвердите, только если деньги действительно переданы и сумма верная.", pay_kb(pid))
    await journal(f"📝 {pay_text(p)} — ждёт подтверждения")


@router.callback_query(F.data.startswith("sp:"))
async def cb_pay_decide(c: CallbackQuery):
    u = me(c.from_user.id)
    _, act, pid = c.data.split(":")
    pid = int(pid)
    p = db.get_payment(pid)
    if not u or not p:
        return await c.answer("Запись не найдена", show_alert=True)
    if act == "cancel":
        if not db.cancel_payment(pid, u):
            return await c.answer("Отозвать нельзя: запись уже обработана", show_alert=True)
        await c.message.edit_text(pay_text(p) + "\n\n🗑 Отозвано.")
        return await c.answer("Отозвано")
    ok, err = db.decide_payment(pid, u, act == "ok")
    if not ok:
        return await c.answer(err, show_alert=True)
    res = "✅ Подтверждено" if act == "ok" else "❌ Отклонено"
    d = db.settlement(p["sender_id"])["debt"]
    tail = f"\nДолг {h(db.user_name(p['sender_id']))} перед {h(ADMIN_NAME)}ом: <b>{_m2(d)}</b>"
    await c.message.edit_text(f"{pay_text(p)}\n\n{res}: {h(u['name'])}{tail}")
    await send(p["created_by"], f"{res}: {h(u['name'])}\n{pay_text(p)}{tail}")
    await journal(f"{res} ({h(u['name'])}): {pay_text(p)}{tail}")
    await c.answer(res, show_alert=True)


# ======================= приложение НОЗИМа: устройства и пароль =======================
def dev_kb(sid):
    return InlineKeyboardMarkup(inline_keyboard=[[ib("✅ Разрешить", f"dev:ok:{sid}"), ib("⛔ Запретить", f"dev:no:{sid}")]])


def newpw_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[ib("🔑 Создать новый пароль", "app:newpw")]])


def _dev_name(ua):
    try:
        import web
        return web.device_name(ua)
    except Exception:
        return (ua or "")[:60]


def app_text():
    rows = db.sessions_list()
    lines = ["📱 <b>Приложение НОЗИМа</b>\n", "Устройства, с которых выполнен вход:"]
    if not rows:
        lines.append("— нет")
    for r in rows:
        st = "✅" if r["approved"] else "⏳ ждёт подтверждения"
        lines.append(f"{st} №{r['sid']}: {h(_dev_name(r['device']))} · IP {h(r['ip'] or '?')} · {local(r['created_at'])}")
    lines.append("\nЕсли видите чужое устройство — отключите его и создайте новый пароль.")
    return "\n".join(lines)


def app_kb():
    rows = [[ib(f"📵 Отключить №{r['sid']}", f"app:kill:{r['sid']}")] for r in db.sessions_list()[:10]]
    rows.append([ib("🔑 Новый пароль", "app:newpw"), ib("📵 Выйти на всех", "app:killall")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def m_app(m: Message, state: FSMContext):
    await state.clear()
    if not is_admin(me(m.from_user.id)):
        return
    await m.answer(app_text(), reply_markup=app_kb())


@router.callback_query(F.data.startswith("dev:"))
async def cb_dev(c: CallbackQuery):
    if not is_admin(me(c.from_user.id)):
        return await c.answer("Только для НОЗИМа", show_alert=True)
    _, act, sid = c.data.split(":")
    sid = int(sid)
    s = db.session_by_id(sid)
    if not s:
        return await c.answer("Запрос устарел или уже обработан", show_alert=True)
    if act == "ok":
        db.approve_session(sid)
        res = "✅ Вход разрешён"
    else:
        db.drop_session_id(sid)
        res = "⛔ Вход запрещён. Если это были не вы — смените пароль."
    db.log(c.from_user.id, "device", None, f"{res} №{sid} IP {s['ip']}")
    await c.message.edit_text(f"🔐 Устройство: {h(_dev_name(s['device']))}, IP {h(s['ip'] or '?')}\n\n{res}",
                              reply_markup=newpw_kb() if act != "ok" else None)
    await journal(f"🔐 {res} (IP {h(s['ip'] or '?')})")
    await c.answer(res, show_alert=True)


@router.callback_query(F.data.startswith("app:"))
async def cb_app(c: CallbackQuery):
    if not is_admin(me(c.from_user.id)):
        return await c.answer("Только для НОЗИМа", show_alert=True)
    parts = c.data.split(":")
    act = parts[1]
    if act == "kill":
        db.drop_session_id(int(parts[2]))
        await c.message.edit_text(app_text(), reply_markup=app_kb())
        return await c.answer("Устройство отключено")
    if act == "killall":
        await c.answer()
        return await c.message.answer("Выйти из приложения на ВСЕХ телефонах?", reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[ib("Да, выйти везде", "app:killallok"), ib("Нет", "app:no")]]))
    if act == "killallok":
        db.drop_all_sessions()
        await c.message.edit_text("📵 Все устройства отключены. Для входа нужен пароль и ваше подтверждение.")
        return await c.answer("Готово")
    if act == "newpw":
        await c.answer()
        return await c.message.answer("Создать новый пароль приложения? Старый перестанет работать, "
                                      "все телефоны выйдут из приложения.", reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[ib("Да, создать", "app:newpwok"), ib("Нет", "app:no")]]))
    if act == "newpwok":
        import secrets
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
        pw = "".join(secrets.choice(alphabet) for _ in range(12))
        db.set_panel_password(pw)
        db.drop_all_sessions()
        db.log(c.from_user.id, "new_password", None, "Пароль приложения изменён, все устройства отключены")
        await c.message.edit_text(
            f"🔑 Новый пароль приложения:\n\n<code>{pw}</code>\n\n"
            f"Все телефоны вышли. Войдите заново: пароль → подтверждение здесь в Telegram → PIN.\n"
            f"⚠️ Удалите это сообщение после входа.")
        await journal("🔑 Пароль приложения изменён, все устройства отключены")
        return await c.answer("Пароль изменён")
    if act == "no":
        await c.message.edit_text("Отменено.")
    await c.answer()


# ======================= выдачи в Excel =======================
XLS_PERIODS = {"today": "Сегодня", "yday": "Вчера", "7": "7 дней"}


def xls_range(p):
    now = datetime.now(TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if p == "today":
        a, z = today, now + timedelta(minutes=1)
    elif p == "yday":
        a, z = today - timedelta(days=1), today
    else:
        a, z = today - timedelta(days=6), now + timedelta(minutes=1)
    return a, z


async def m_xls(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER):
        return
    who = "все выдачи" if is_admin(u) else "ваши выдачи"
    await m.answer(f"📥 Отчёт «Выданные деньги» в Excel ({who}). За какой период?",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[ib(v, f"xls:{k}") for k, v in XLS_PERIODS.items()]]))


@router.callback_query(F.data.startswith("xls:"))
async def cb_xls(c: CallbackQuery):
    u = me(c.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_CASHIER):
        return await c.answer("Нет доступа")
    p = c.data[4:]
    if p not in XLS_PERIODS:
        return await c.answer()
    a, z = xls_range(p)
    rows = db.issued_between(a.astimezone(timezone.utc), z.astimezone(timezone.utc),
                             None if is_admin(u) else u["tg_id"])
    end_show = min(z, datetime.now(TZ))
    period_text = (f"Период: {XLS_PERIODS[p]} — с {a:%d.%m.%Y %H:%M} по {end_show:%d.%m.%Y %H:%M}"
                   + ("" if is_admin(u) else f" · выдал: {u['name']}"))
    data = excel.issued_report(db, rows, "Выданные деньги", period_text, local)
    usd = sum(t["amount_usd"] or 0 for t in rows)
    uzs = sum(t["amount_uzs"] or 0 for t in rows)
    fname = f"vydano_{p}_{a:%Y-%m-%d}.xlsx"
    await c.message.answer_document(BufferedInputFile(data, filename=fname),
                                    caption=f"📥 Выдано · {XLS_PERIODS[p]}: {len(rows)} шт · {money(usd, uzs)}")
    await c.answer()


# ======================= отчёты =======================
PERIODS = {"today": "Сегодня", "7": "7 дней", "30": "30 дней", "all": "Всё время"}


def period_start(p):
    if p == "all":
        return None
    now = datetime.now(TZ)
    if p == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = now - timedelta(days=int(p))
    return start.astimezone(timezone.utc)


def block(title, s):
    return (f"<b>{title}</b>\n"
            f"  Создано: {s['created']['n']} · {money(s['created']['usd'], s['created']['uzs'])}\n"
            f"  Выдано: {s['issued']['n']} · {money(s['issued']['usd'], s['issued']['uzs'])}\n"
            f"  Не выдано (сейчас): {s['pending']['n']} · {money(s['pending']['usd'], s['pending']['uzs'])}")


def report_text(u, p):
    since = period_start(p)
    head = f"📊 <b>Отчёт: {PERIODS[p]}</b>\n\n"
    if not is_admin(u):
        txt = head + block(h(u["name"]), db.stats(since, u["tg_id"]))
        return txt + ("\n\n" + settle_short(u["tg_id"], since) if u["role"] == ROLE_SENDER else "")
    parts = [head + cash_text(), "━━━ По создателям ━━━"]
    for cr in db.creators():
        s = db.stats(since, cr["tg_id"])
        if cr["active"] or s["created"]["n"] or s["pending"]["n"]:
            txt = block("👤 " + h(cr["name"]), s)
            if cr["role"] == ROLE_SENDER:
                txt += "\n" + settle_short(cr["tg_id"], since)
            parts.append(txt)
    parts.append("━━━━━━━━━━━━")
    parts.append(block("Σ Итого", db.stats(since)))
    return "\n\n".join(parts)


def report_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [ib(v, f"rep:{k}") for k, v in PERIODS.items()],
        [ib("📥 Выгрузить в Excel (CSV)", "rep:csv")]])


async def m_report(m: Message, state: FSMContext):
    await state.clear()
    u = me(m.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_SENDER, ROLE_CASHIER):
        return
    await m.answer(report_text(u, "today"), reply_markup=report_kb())


@router.callback_query(F.data.startswith("rep:"))
async def cb_report(c: CallbackQuery):
    u = me(c.from_user.id)
    if not u or u["role"] not in (ROLE_ADMIN, ROLE_SENDER, ROLE_CASHIER):
        return await c.answer()
    p = c.data[4:]
    if p == "csv":
        cid = None if is_admin(u) else u["tg_id"]
        data = export_csv(db, cid)
        rows = db.all_transfers(cid)
        fname = f"perevody_{datetime.now(TZ):%Y-%m-%d}.csv"
        await c.message.answer_document(BufferedInputFile(data, filename=fname),
                                        caption=f"Переводов: {len(rows)}")
        return await c.answer()
    try:
        await c.message.edit_text(report_text(u, p), reply_markup=report_kb())
    except Exception:
        pass
    await c.answer()


# ======================= пользователи =======================
USERS_HELP = (
    "\n\n<b>Команды:</b>\n"
    "<code>/add_sender ID Имя</code> — добавить отправителя\n"
    "<code>/add_cashier ID Имя</code> — добавить раздатчика\n"
    "<code>/rename ID Новое имя</code> — переименовать\n"
    "<code>/remove ID</code> — отключить пользователя\n\n"
    "ID человек узнаёт, написав боту /start или /id."
)


@router.message(Command("users"))
async def m_users(m: Message, state: FSMContext):
    await state.clear()
    if not is_admin(me(m.from_user.id)):
        return
    lines = [f"{ROLE_NAMES[x['role']]}: <b>{h(x['name'])}</b> · <code>{x['tg_id']}</code>" for x in db.users()]
    await m.answer("👥 <b>Пользователи</b>\n\n" + "\n".join(lines) + USERS_HELP)


@router.message(Command("add_sender", "add_cashier", "rename"))
async def cmd_add(m: Message):
    if not is_admin(me(m.from_user.id)):
        return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].lstrip("-").isdigit():
        return await m.answer("Формат: <code>/add_sender 123456789 Отправитель 1</code>")
    cmd, uid, name = parts[0].lstrip("/").split("@")[0], int(parts[1]), parts[2].strip()
    if uid == ADMIN_ID:
        return await m.answer("Это ID админа.")
    if cmd == "rename":
        u = db.get_user(uid)
        if not u:
            return await m.answer("Пользователь не найден.")
        role = u["role"]
    else:
        role = ROLE_SENDER if cmd == "add_sender" else ROLE_CASHIER
    db.upsert_user(uid, name, role)
    db.log(m.from_user.id, "user", None, f"{cmd} {uid} {name}")
    await m.answer(f"Готово: {h(name)} — {ROLE_NAMES[role]}.")
    if cmd != "rename":
        await send(uid, f"Вас добавили в бот переводов как «{ROLE_NAMES[role]}». Нажмите /start")


@router.message(Command("remove"))
async def cmd_remove(m: Message):
    if not is_admin(me(m.from_user.id)):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        return await m.answer("Формат: <code>/remove 123456789</code>")
    ok = db.deactivate_user(int(parts[1]))
    db.log(m.from_user.id, "user", None, f"remove {parts[1]}")
    await m.answer("Пользователь отключён." if ok else "Не найден (или это админ).")


MENU_FUNCS = {B_NEW: None}  # заполняется ниже


@router.message()
async def fallback(m: Message, state: FSMContext):
    u = me(m.from_user.id)
    if await state.get_state():
        await m.answer("Ожидаю другой ввод. Нажмите «🚫 Отмена», чтобы выйти.")
    elif u:
        await m.answer("Выберите действие в меню.", reply_markup=menu_kb(u))
    else:
        await start(m, state)


MENU_FUNCS.update({
    B_NEW: new_transfer, B_PENDING: m_pending, B_ALL: m_all, B_MINE: m_mine,
    B_SEARCH: m_search, B_CASH: m_cash, B_REPORT: m_report, B_USERS: m_users,
    B_SETTLE: m_settle, B_SETTLE_ME: m_settle, B_APP: m_app, B_XLS: m_xls,
})


# ======================= запуск =======================
async def main():
    global bot
    if not BOT_TOKEN or not ADMIN_ID:
        raise SystemExit("Заполните BOT_TOKEN и ADMIN_ID в файле .env")
    old_admin = db.get_setting("admin_id")
    if not old_admin:   # первая версия без этой настройки: старого админа ищем в базе
        r = db.conn.execute("SELECT tg_id FROM users WHERE role=? AND tg_id!=? ORDER BY rowid LIMIT 1",
                            (ROLE_ADMIN, ADMIN_ID)).fetchone()
        old_admin = str(r["tg_id"]) if r else None
    if old_admin and int(old_admin) != ADMIN_ID:
        logging.warning("ADMIN_ID изменён: %s → %s, переношу историю", old_admin, ADMIN_ID)
        db.migrate_user_id(int(old_admin), ADMIN_ID)
        migrated_from = old_admin
    else:
        migrated_from = None
    db.set_setting("admin_id", str(ADMIN_ID))
    db.upsert_user(ADMIN_ID, ADMIN_NAME, ROLE_ADMIN)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    asyncio.create_task(reminder_loop())
    if migrated_from:
        await send(ADMIN_ID, f"✅ Аккаунт {h(ADMIN_NAME)}а обновлён. Вся история перенесена на этот Telegram. "
                             f"Старый аккаунт (ID {migrated_from}) больше не имеет доступа. Нажмите /start")
        await journal(f"🔄 ID {h(ADMIN_NAME)}а изменён: {migrated_from} → {ADMIN_ID}")
    if PANEL_PASSWORD:
        import web  # веб-панель НОЗИМа (для APK)
        await web.start(sys.modules[__name__])
    else:
        logging.info("PANEL_PASSWORD не задан — веб-панель выключена")
    logging.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
