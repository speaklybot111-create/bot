import asyncio
import logging
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from google import genai

logging.basicConfig(level=logging.INFO)

# ---------- SOZLAMALAR (Railway Variables) ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
OWNER_ID = int(os.getenv("OWNER_ID", "8355611778"))
DB_PATH = os.getenv("DB_PATH", "bot.db")
DEFAULT_CARD = os.getenv("CARD", "")

# Tariflar: kod -> (nomi, kunlar). Narxlarni admin paneldan o'zgartirasiz.
PLANS = {"day": ("Kunlik", 1), "week": ("Haftalik", 7), "month": ("Oylik", 30)}
DEFAULT_PRICES = {
    "day": os.getenv("PRICE_DAY", "5000"),
    "week": os.getenv("PRICE_WEEK", "20000"),
    "month": os.getenv("PRICE_MONTH", "60000"),
}
TZ = timezone(timedelta(hours=5))  # O'zbekiston vaqti
LEVELS = ["A1", "A2", "B1", "B2", "C1"]

if not BOT_TOKEN or not GEMINI_API_KEY:
    raise SystemExit("BOT_TOKEN va GEMINI_API_KEY o'rnatilmagan")

# ---------- BAZA ----------
try:
    db = sqlite3.connect(DB_PATH)
except sqlite3.OperationalError:
    logging.warning("DB_PATH (%s) ochilmadi, vaqtinchalik bot.db ishlatiladi. Volume ni tekshiring!", DB_PATH)
    DB_PATH = "bot.db"
    db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, name TEXT DEFAULT '', username TEXT DEFAULT '',
    paid INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, level TEXT DEFAULT 'A2',
    tasks_today INTEGER DEFAULT 0, last_day TEXT DEFAULT '',
    total_tasks INTEGER DEFAULT 0, joined INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS staff(id INTEGER PRIMARY KEY, role TEXT);
CREATE TABLE IF NOT EXISTS payments(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, file_id TEXT,
    amount INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', created INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id INTEGER, title TEXT,
    kind TEXT, body TEXT DEFAULT '', file_id TEXT DEFAULT '',
    level TEXT DEFAULT 'ALL', active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS submissions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, student_id INTEGER,
    teacher_id INTEGER, created INTEGER);
"""
)


def add_col(table, col_def):
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
    except sqlite3.OperationalError:
        pass


for _c in (
    "lang TEXT DEFAULT 'uz'",
    "chats_today INTEGER DEFAULT 0",
    "chats_day TEXT DEFAULT ''",
    "paid_until INTEGER DEFAULT 0",
    "sub_days INTEGER DEFAULT 0",
    "reminded INTEGER DEFAULT 0",
):
    add_col("users", _c)
for _c in ("plan TEXT DEFAULT ''", "days INTEGER DEFAULT 0"):
    add_col("payments", _c)
# eski "paid" foydalanuvchilarga bir martalik 30 kun beramiz
db.execute("UPDATE users SET paid_until=?, sub_days=30 WHERE paid=1 AND paid_until=0", (int(time.time()) + 30 * 86400,))
db.execute("UPDATE users SET paid=0 WHERE paid=1")
db.execute("INSERT OR REPLACE INTO staff(id, role) VALUES(?, 'owner')", (OWNER_ID,))
db.commit()


def run(sql, args=()):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def get(sql, args=()):
    return db.execute(sql, args).fetchone()


def rows(sql, args=()):
    return db.execute(sql, args).fetchall()


def setting(key, default):
    r = get("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    run("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, str(value)))


# ---------- ROLLAR ----------
def role(uid):
    r = get("SELECT role FROM staff WHERE id=?", (uid,))
    return r["role"] if r else None


def is_staff(uid):
    return role(uid) is not None


def is_owner(uid):
    return role(uid) == "owner"


def is_admin(uid):
    return role(uid) in ("owner", "admin")


def can_teach(uid):
    return role(uid) in ("owner", "admin", "teacher")


ROLE_LABEL = {"owner": "👑 Ega", "admin": "🛡 Admin", "teacher": "👨‍🏫 Ustoz"}


# ---------- FOYDALANUVCHI / OBUNA ----------
def fmt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def price(plan):
    return int(setting(f"price_{plan}", DEFAULT_PRICES[plan]))


def ensure_user(u):
    run(
        "INSERT OR IGNORE INTO users(id, name, username, joined) VALUES(?,?,?,?)",
        (u.id, u.full_name, u.username or "", int(time.time())),
    )
    run("UPDATE users SET name=?, username=? WHERE id=?", (u.full_name, u.username or "", u.id))


def has_access(uid):
    if is_staff(uid):
        return True
    r = get("SELECT paid_until FROM users WHERE id=?", (uid,))
    return bool(r and r["paid_until"] > time.time())


def extend(uid, days):
    run("INSERT OR IGNORE INTO users(id, joined) VALUES(?,?)", (uid, int(time.time())))
    now = int(time.time())
    cur = get("SELECT paid_until FROM users WHERE id=?", (uid,))["paid_until"] or 0
    new = max(now, cur) + days * 86400
    run("UPDATE users SET paid_until=?, sub_days=? WHERE id=?", (new, days, uid))
    return new


def chat_used(uid):
    u = get("SELECT chats_today, chats_day FROM users WHERE id=?", (uid,))
    if not u or u["chats_day"] != str(date.today()):
        return 0
    return u["chats_today"]


def chat_ok(uid):
    return is_staff(uid) or chat_used(uid) < int(setting("chat_limit", "30"))


def chat_use(uid):
    run("UPDATE users SET chats_today=?, chats_day=? WHERE id=?", (chat_used(uid) + 1, str(date.today()), uid))


# ---------- AI (faqat savol-javob) ----------
ai = genai.Client(api_key=GEMINI_API_KEY)
LAST_ERROR = {"text": "Hali xato bo'lmagan"}


async def ask_ai(prompt):
    try:
        r = await ai.aio.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        text = (r.text or "").strip()
        return text or None
    except Exception as e:
        logging.exception("Gemini xatosi")
        LAST_ERROR["text"] = f"{type(e).__name__}: {e}"[:900]
        return None


def chat_prompt(level, history, question):
    convo = "\n".join(f"{r}: {t}" for r, t in history)
    return (
        "You are a friendly AI assistant and English teacher inside a Telegram bot. "
        "Answer the user's question helpfully on any topic. Reply in the same language "
        "the user wrote in (Uzbek in Latin script, or English). "
        f"The user's English level is {level}; when explaining English, keep it simple. "
        "Keep the answer under 150 words. Plain text only, no markdown.\n\n"
        f"Conversation so far:\n{convo}\n\nUser: {question}\nAssistant:"
    )


# ---------- UI ----------
BTN_TASKS = "📚 Topshiriqlar"
BTN_LEVEL = "🎚 Daraja"
BTN_PROFILE = "👤 Profilim"
BTN_TEACHER = "👨‍🏫 Ustoz paneli"
BTN_ADMIN = "🛠 Admin panel"


def menu(uid):
    kb = [
        [KeyboardButton(text=BTN_TASKS)],
        [KeyboardButton(text=BTN_LEVEL), KeyboardButton(text=BTN_PROFILE)],
    ]
    extra = []
    if can_teach(uid):
        extra.append(KeyboardButton(text=BTN_TEACHER))
    if is_admin(uid):
        extra.append(KeyboardButton(text=BTN_ADMIN))
    if extra:
        kb.append(extra)
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def ikb(rows_):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows_]
    )


def plans_kb():
    return ikb([[(f"{name} ({d} kun) — {price(k)} so'm", f"plan:{k}")] for k, (name, d) in PLANS.items()])


def pay_prompt():
    tariffs = "\n".join(f"• {name} ({d} kun): {price(k)} so'm" for k, (name, d) in PLANS.items())
    return (
        "👋 Salom! Bu inglizcha o'quv boti.\n\n"
        "Ichida: ustozlarning yozma va PDF topshiriqlari, ustozdan izoh va "
        "o'zbek yoki ingliz tilida AI bilan savol-javob.\n\n"
        f"💰 Tariflar:\n{tariffs}\n\nTarifni tanlang 👇"
    )


async def safe_send(bot, uid, text, **kw):
    try:
        await bot.send_message(uid, text, **kw)
        return True
    except Exception:
        return False


# ---------- HOLATLAR ----------
class Pay(StatesGroup):
    receipt = State()


class Answer(StatesGroup):
    wait = State()


class Feedback(StatesGroup):
    text = State()


class TaskAdd(StatesGroup):
    title = State()
    level = State()
    content = State()


class Admin(StatesGroup):
    input = State()


router = Router()


class BanMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if u and not is_staff(u.id):
            r = get("SELECT banned FROM users WHERE id=?", (u.id,))
            if r and r["banned"]:
                return
        return await handler(event, data)


# ---------- BOSHLASH ----------
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    if has_access(m.from_user.id):
        await m.answer(
            "👋 Xush kelibsiz! Istalgan savolni o'zbek yoki ingliz tilida yozing yoki menyudan tanlang.",
            reply_markup=menu(m.from_user.id),
        )
    else:
        await m.answer(pay_prompt(), reply_markup=plans_kb())


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=menu(m.from_user.id) if has_access(m.from_user.id) else None)


# ---------- TO'LOV ----------
@router.callback_query(F.data.regexp(r"^plan:(day|week|month)$"))
async def plan_pick(c: CallbackQuery, state: FSMContext):
    await c.answer()
    plan = c.data.split(":")[1]
    name, days = PLANS[plan]
    card = setting("card", DEFAULT_CARD) or "Karta raqami hali kiritilmagan, admin bilan bog'laning."
    await state.set_state(Pay.receipt)
    await state.update_data(plan=plan)
    await c.message.answer(
        f"💳 {name} tarif ({days} kun)\n\nSumma: {price(plan)} so'm\nKarta: {card}\n\n"
        "To'lovni qiling va chekni (rasm yoki fayl) shu yerga yuboring.\nBekor qilish: /cancel"
    )


@router.message(Pay.receipt, F.photo | F.document)
async def got_receipt(m: Message, state: FSMContext):
    plan = (await state.get_data()).get("plan")
    if plan not in PLANS:
        await state.clear()
        return await m.answer("Tarifni qayta tanlang:", reply_markup=plans_kb())
    ensure_user(m.from_user)
    name, days = PLANS[plan]
    amount = price(plan)
    cur = run(
        "INSERT INTO payments(user_id, file_id, amount, plan, days, created) VALUES(?,?,?,?,?,?)",
        (m.from_user.id, "", amount, plan, days, int(time.time())),
    )
    pid = cur.lastrowid
    caption = (
        f"💳 Yangi to'lov #{pid}\n👤 {m.from_user.full_name} (@{m.from_user.username or '-'})\n"
        f"🆔 {m.from_user.id}\n📦 {name} ({days} kun)\n💰 {amount} so'm"
    )
    kb = ikb([[("✅ Tasdiqlash", f"ok:{pid}"), ("❌ Rad etish", f"no:{pid}")]])
    for s in rows("SELECT id FROM staff WHERE role IN ('owner','admin')"):
        try:
            await m.copy_to(s["id"], caption=caption, reply_markup=kb)
        except Exception:
            pass
    await state.clear()
    await m.answer("⏳ Chek adminga yuborildi. Tasdiqlangach xabar keladi.")


@router.message(Pay.receipt)
async def receipt_wrong(m: Message):
    await m.answer("📸 Iltimos, chek rasmini yoki faylini yuboring. Bekor qilish: /cancel")


@router.callback_query(F.data.regexp(r"^(ok|no):\d+$"))
async def pay_decision(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    act, pid = c.data.split(":")
    p = get("SELECT * FROM payments WHERE id=?", (int(pid),))
    if not p or p["status"] != "pending":
        return await c.answer("Bu to'lov allaqachon ko'rib chiqilgan", show_alert=True)
    if act == "ok":
        run("UPDATE payments SET status='approved' WHERE id=?", (p["id"],))
        until = extend(p["user_id"], p["days"] or 30)
        await safe_send(
            c.bot, p["user_id"], f"✅ To'lov tasdiqlandi! Obuna {fmt(until)} gacha.", reply_markup=menu(p["user_id"])
        )
        mark = f"✅ Tasdiqlandi ({c.from_user.full_name})"
    else:
        run("UPDATE payments SET status='rejected' WHERE id=?", (p["id"],))
        await safe_send(c.bot, p["user_id"], "❌ To'lovingiz rad etildi. Muammo bo'lsa admin bilan bog'laning.")
        mark = f"❌ Rad etildi ({c.from_user.full_name})"
    try:
        await c.message.edit_caption(caption=(c.message.caption or "") + f"\n\n{mark}", reply_markup=None)
    except Exception:
        pass
    await c.answer("Bajarildi")


@router.callback_query(F.data == "renew")
async def renew(c: CallbackQuery):
    await c.answer()
    await c.message.answer(pay_prompt(), reply_markup=plans_kb())


# ---------- PROFIL VA DARAJA ----------
@router.message(F.text == BTN_PROFILE)
async def profile(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    uid = m.from_user.id
    u = get("SELECT level, paid_until FROM users WHERE id=?", (uid,))
    if is_staff(uid):
        sub = f"{ROLE_LABEL[role(uid)]} (cheksiz)"
        left = "cheksiz"
    else:
        sub = f"{fmt(u['paid_until'])} gacha" if u["paid_until"] > time.time() else "yo'q (muddat tugagan)"
        left = max(0, int(setting("chat_limit", "30")) - chat_used(uid))
    await m.answer(
        f"👤 Profil\n\n🎚 Daraja: {u['level']}\n💎 Obuna: {sub}\n💬 Bugun qolgan savollar: {left}",
        reply_markup=None if is_staff(uid) else ikb([[("💳 Obunani uzaytirish", "renew")]]),
    )


@router.message(F.text == BTN_LEVEL)
async def level_menu(m: Message, state: FSMContext):
    await state.clear()
    if not has_access(m.from_user.id):
        return await m.answer(pay_prompt(), reply_markup=plans_kb())
    u = get("SELECT level FROM users WHERE id=?", (m.from_user.id,))
    await m.answer(
        f"🎚 Hozirgi darajangiz: {u['level']}\nYangisini tanlang:",
        reply_markup=ikb([[(l, f"lvl:{l}") for l in LEVELS]]),
    )


@router.callback_query(F.data.startswith("lvl:"))
async def level_set(c: CallbackQuery):
    lvl = c.data.split(":")[1]
    if lvl in LEVELS:
        run("UPDATE users SET level=? WHERE id=?", (lvl, c.from_user.id))
        await c.message.edit_text(f"✅ Daraja: {lvl}")
    await c.answer()


# ---------- O'QUVCHI: TOPSHIRIQLAR ----------
@router.message(F.text == BTN_TASKS)
async def tasks_list(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    uid = m.from_user.id
    if not has_access(uid):
        return await m.answer(pay_prompt(), reply_markup=plans_kb())
    level = get("SELECT level FROM users WHERE id=?", (uid,))["level"]
    ts = rows(
        "SELECT id, title, kind FROM tasks WHERE active=1 AND (level='ALL' OR level=?) ORDER BY id DESC LIMIT 20",
        (level,),
    )
    if not ts:
        return await m.answer(f"📭 {level} darajasi uchun hozircha topshiriq yo'q. Darajani o'zgartirib ko'ring.")
    kb = ikb([[(f"{'📄' if t['kind'] == 'pdf' else '📝'} {t['title']}", f"tk:{t['id']}")] for t in ts])
    await m.answer(f"📚 {level} darajasi topshiriqlari:", reply_markup=kb)


@router.callback_query(F.data.regexp(r"^tk:\d+$"))
async def show_task(c: CallbackQuery):
    uid = c.from_user.id
    if not has_access(uid):
        return await c.answer("Obuna kerak", show_alert=True)
    t = get("SELECT * FROM tasks WHERE id=? AND active=1", (int(c.data[3:]),))
    if not t:
        return await c.answer("Topshiriq topilmadi", show_alert=True)
    await c.answer()
    kb = ikb([[("✍️ Javob yuborish", f"ans:{t['id']}")]])
    lvl = "barcha darajalar" if t["level"] == "ALL" else t["level"]
    head = f"{'📄' if t['kind'] == 'pdf' else '📝'} {t['title']}\n🎚 Daraja: {lvl}"
    if t["kind"] == "pdf":
        cap = head + (f"\n\n{t['body']}" if t["body"] else "")
        await c.message.answer_document(t["file_id"], caption=cap[:1000], reply_markup=kb)
    else:
        await c.message.answer((head + "\n\n" + t["body"])[:4000], reply_markup=kb)


@router.callback_query(F.data.regexp(r"^ans:\d+$"))
async def answer_start(c: CallbackQuery, state: FSMContext):
    if not has_access(c.from_user.id):
        return await c.answer("Obuna kerak", show_alert=True)
    await c.answer()
    await state.set_state(Answer.wait)
    await state.update_data(task_id=int(c.data[4:]))
    await c.message.answer("✍️ Javobingizni yuboring (matn, rasm yoki fayl).\nBekor qilish: /cancel")


@router.message(Answer.wait)
async def answer_receive(m: Message, state: FSMContext):
    if not (m.text or m.photo or m.document):
        return await m.answer("Matn, rasm yoki fayl yuboring. Bekor qilish: /cancel")
    data = await state.get_data()
    t = get("SELECT * FROM tasks WHERE id=?", (data.get("task_id"),))
    if not t:
        await state.clear()
        return await m.answer("Topshiriq topilmadi.", reply_markup=menu(m.from_user.id))
    cur = run(
        "INSERT INTO submissions(task_id, student_id, teacher_id, created) VALUES(?,?,?,?)",
        (t["id"], m.from_user.id, t["teacher_id"], int(time.time())),
    )
    sid = cur.lastrowid
    header = (
        f"📥 Yangi javob #{sid}\n📌 Topshiriq: {t['title']}\n"
        f"👤 {m.from_user.full_name} (@{m.from_user.username or '-'}) | 🆔 {m.from_user.id}"
    )
    kb = ikb([[("💬 Izoh yozish", f"fb:{sid}")]])
    sent = False
    for target in (t["teacher_id"], OWNER_ID):
        try:
            await m.bot.send_message(target, header)
            await m.copy_to(target, reply_markup=kb)
            sent = True
            break
        except Exception:
            continue
    await state.clear()
    await m.answer(
        "✅ Javobingiz ustozga yuborildi." if sent else "⚠️ Javobni yuborib bo'lmadi, keyinroq urinib ko'ring.",
        reply_markup=menu(m.from_user.id),
    )


# ---------- USTOZ: IZOH ----------
@router.callback_query(F.data.regexp(r"^fb:\d+$"))
async def feedback_start(c: CallbackQuery, state: FSMContext):
    sub = get("SELECT * FROM submissions WHERE id=?", (int(c.data[3:]),))
    if not sub or not (c.from_user.id == sub["teacher_id"] or is_admin(c.from_user.id)):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    await state.set_state(Feedback.text)
    await state.update_data(sub_id=sub["id"])
    await c.message.answer("✍️ O'quvchiga izohingizni yozing.\nBekor qilish: /cancel")


@router.message(Feedback.text, F.text)
async def feedback_send(m: Message, state: FSMContext):
    sub = get("SELECT * FROM submissions WHERE id=?", ((await state.get_data()).get("sub_id"),))
    await state.clear()
    if not sub:
        return await m.answer("Javob topilmadi.")
    t = get("SELECT title FROM tasks WHERE id=?", (sub["task_id"],))
    ok = await safe_send(
        m.bot, sub["student_id"], f"👨‍🏫 Ustoz izohi\n📌 {t['title'] if t else ''}\n\n{m.text}"
    )
    await m.answer("✅ Izoh o'quvchiga yuborildi." if ok else "⚠️ O'quvchiga yuborib bo'lmadi.")


# ---------- USTOZ PANELI ----------
def teacher_kb():
    return ikb(
        [
            [("📝 Yozma topshiriq", "t:text"), ("📄 PDF topshiriq", "t:pdf")],
            [("📋 Mening topshiriqlarim", "t:list")],
        ]
    )


@router.message(Command("ustoz"))
@router.message(F.text == BTN_TEACHER)
async def teacher_panel(m: Message, state: FSMContext):
    if not can_teach(m.from_user.id):
        return
    await state.clear()
    await m.answer("👨‍🏫 Ustoz paneli", reply_markup=teacher_kb())


@router.callback_query(F.data.regexp(r"^t:(text|pdf)$"))
async def task_add_start(c: CallbackQuery, state: FSMContext):
    if not can_teach(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    await state.set_state(TaskAdd.title)
    await state.update_data(kind=c.data.split(":")[1])
    await c.message.answer("Topshiriq sarlavhasini yuboring (masalan: Present Simple mashq).\nBekor qilish: /cancel")


@router.message(TaskAdd.title, F.text)
async def task_add_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip()[:100])
    await state.set_state(TaskAdd.level)
    await m.answer(
        "Qaysi daraja uchun?",
        reply_markup=ikb([[(l, f"tl:{l}") for l in LEVELS], [("Barcha darajalar", "tl:ALL")]]),
    )


@router.callback_query(TaskAdd.level, F.data.startswith("tl:"))
async def task_add_level(c: CallbackQuery, state: FSMContext):
    lvl = c.data.split(":")[1]
    if lvl != "ALL" and lvl not in LEVELS:
        return await c.answer()
    await c.answer()
    await state.update_data(level=lvl)
    await state.set_state(TaskAdd.content)
    kind = (await state.get_data())["kind"]
    if kind == "pdf":
        await c.message.answer("📄 PDF faylni yuboring. Fayl izohiga (caption) qisqa tushuntirish yozsangiz bo'ladi.")
    else:
        await c.message.answer("📝 Topshiriq matnini yuboring.")


@router.message(TaskAdd.content)
async def task_add_content(m: Message, state: FSMContext):
    data = await state.get_data()
    if data["kind"] == "pdf":
        d = m.document
        if not d or not (d.mime_type == "application/pdf" or (d.file_name or "").lower().endswith(".pdf")):
            return await m.answer("❌ Faqat PDF fayl yuboring. Bekor qilish: /cancel")
        body, file_id = (m.caption or "")[:900], d.file_id
    else:
        if not m.text:
            return await m.answer("❌ Matn yuboring. Bekor qilish: /cancel")
        body, file_id = m.text[:3500], ""
    cur = run(
        "INSERT INTO tasks(teacher_id, title, kind, body, file_id, level, created) VALUES(?,?,?,?,?,?,?)",
        (m.from_user.id, data["title"], data["kind"], body, file_id, data["level"], int(time.time())),
    )
    await state.clear()
    await m.answer(f"✅ Topshiriq qo'shildi (#{cur.lastrowid}).", reply_markup=teacher_kb())


@router.callback_query(F.data == "t:list")
async def task_list(c: CallbackQuery):
    uid = c.from_user.id
    if not can_teach(uid):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    await c.answer()
    ts = rows(
        "SELECT id, title, kind, level FROM tasks WHERE active=1 AND (teacher_id=? OR ?=1) ORDER BY id DESC LIMIT 30",
        (uid, 1 if is_admin(uid) else 0),
    )
    if not ts:
        return await c.message.answer("📭 Hozircha topshiriq yo'q.")
    kb = ikb([[(f"🗑 #{t['id']} {t['title']} ({t['level']})", f"td:{t['id']}")] for t in ts])
    await c.message.answer("🗑 O'chirmoqchi bo'lgan topshiriqni bosing:", reply_markup=kb)


@router.callback_query(F.data.regexp(r"^td:\d+$"))
async def task_delete(c: CallbackQuery):
    t = get("SELECT * FROM tasks WHERE id=?", (int(c.data[3:]),))
    if not t or not (t["teacher_id"] == c.from_user.id or is_admin(c.from_user.id)):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    run("UPDATE tasks SET active=0 WHERE id=?", (t["id"],))
    await c.answer("🗑 O'chirildi", show_alert=True)
    try:
        new = [[b for b in r if b.callback_data != c.data] for r in c.message.reply_markup.inline_keyboard]
        new = [r for r in new if r]
        await c.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=new))
    except Exception:
        pass


# ---------- ADMIN PANEL ----------
OWNER_ONLY = {"addadmin", "addowner"}
ID_ACTIONS = {"grant", "revoke", "ban", "unban", "find", "addadmin", "addowner", "addteacher", "rmstaff"}
PRICE_ACTIONS = {"pday": "day", "pweek": "week", "pmonth": "month"}
PROMPTS = {
    "grant": "✅ Obuna beriladigan foydalanuvchi ID va kunlar sonini yuboring.\nMasalan: 123456789 30\n(kun yozilmasa 30 kun beriladi)",
    "revoke": "⛔ Obunasi olinadigan foydalanuvchi ID sini yuboring:",
    "ban": "🚫 Ban qilinadigan foydalanuvchi ID sini yuboring:",
    "unban": "♻️ Bandan chiqariladigan foydalanuvchi ID sini yuboring:",
    "find": "🔎 Foydalanuvchi ID sini yuboring:",
    "addadmin": "➕ Yangi admin ID sini yuboring:",
    "addowner": "👑 Yangi ega ID sini yuboring:",
    "addteacher": "👨‍🏫 Yangi ustoz ID sini yuboring:",
    "rmstaff": "➖ O'chiriladigan xodim (ustoz/admin) ID sini yuboring:",
    "bc": "📢 Hammaga yuboriladigan xabar matnini yuboring:",
    "pday": "💰 Kunlik tarif narxini (so'mda, faqat raqam) yuboring:",
    "pweek": "💰 Haftalik tarif narxini (so'mda, faqat raqam) yuboring:",
    "pmonth": "💰 Oylik tarif narxini (so'mda, faqat raqam) yuboring:",
    "card": "💳 Karta raqami va egasining ismini yuboring:",
    "climit": "💬 Kunlik chat (savol-javob) limitini (raqam) yuboring:",
}


def admin_kb(uid):
    r = [
        [("📊 Statistika", "a:stats"), ("📢 Xabar yuborish", "a:bc")],
        [("✅ Obuna berish", "a:grant"), ("⛔ Obunani olish", "a:revoke")],
        [("🚫 Ban", "a:ban"), ("♻️ Unban", "a:unban")],
        [("💰 Kunlik narx", "a:pday"), ("💰 Haftalik narx", "a:pweek")],
        [("💰 Oylik narx", "a:pmonth"), ("💳 Karta", "a:card")],
        [("💬 Chat limiti", "a:climit"), ("🔎 Foydalanuvchi", "a:find")],
        [("👨‍🏫 Ustoz qo'shish", "a:addteacher"), ("➖ Xodimni o'chirish", "a:rmstaff")],
        [("📋 Xodimlar", "a:list")],
    ]
    if is_owner(uid):
        r.append([("➕ Admin qo'shish", "a:addadmin"), ("👑 Ega qo'shish", "a:addowner")])
    return ikb(r)


def stats_text():
    now = int(time.time())
    users = get("SELECT COUNT(*) c FROM users")["c"]
    active = get("SELECT COUNT(*) c FROM users WHERE paid_until>?", (now,))["c"]
    banned = get("SELECT COUNT(*) c FROM users WHERE banned=1")["c"]
    pending = get("SELECT COUNT(*) c FROM payments WHERE status='pending'")["c"]
    tasks = get("SELECT COUNT(*) c FROM tasks WHERE active=1")["c"]
    subs = get("SELECT COUNT(*) c FROM submissions")["c"]
    inc = get("SELECT COALESCE(SUM(amount),0) c FROM payments WHERE status='approved'")["c"]
    prices = " | ".join(f"{name}: {price(k)}" for k, (name, _) in PLANS.items())
    return (
        "📊 Statistika\n\n"
        f"👥 Foydalanuvchilar: {users}\n💎 Faol obunachilar: {active}\n🚫 Banlangan: {banned}\n"
        f"⏳ Kutilayotgan to'lovlar: {pending}\n📚 Faol topshiriqlar: {tasks}\n"
        f"📥 Kelgan javoblar: {subs}\n💰 Tasdiqlangan tushum: {inc} so'm\n\n"
        f"Narxlar (so'm): {prices}\nChat limiti: {setting('chat_limit', '30')}/kun"
    )


@router.message(Command("admin"))
@router.message(F.text == BTN_ADMIN)
async def admin_panel(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    await m.answer("🛠 Admin panel", reply_markup=admin_kb(m.from_user.id))


@router.callback_query(F.data.startswith("a:"))
async def admin_cb(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not is_admin(uid):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    act = c.data[2:]
    if act in OWNER_ONLY and not is_owner(uid):
        return await c.answer("Faqat ega uchun", show_alert=True)
    await c.answer()
    if act == "stats":
        return await c.message.answer(stats_text())
    if act == "list":
        order = {"owner": 0, "admin": 1, "teacher": 2}
        st = sorted(rows("SELECT * FROM staff"), key=lambda s: order.get(s["role"], 9))
        lines = [f"{ROLE_LABEL.get(s['role'], s['role'])}: {s['id']}" for s in st]
        return await c.message.answer("📋 Xodimlar:\n\n" + "\n".join(lines))
    if act not in PROMPTS:
        return
    await state.set_state(Admin.input)
    await state.update_data(action=act)
    await c.message.answer(PROMPTS[act] + "\n\nBekor qilish: /cancel")


@router.message(Admin.input, F.text)
async def admin_input(m: Message, state: FSMContext):
    uid = m.from_user.id
    act = (await state.get_data()).get("action")
    if not is_admin(uid) or (act in OWNER_ONLY and not is_owner(uid)):
        return await state.clear()
    t = m.text.strip()
    target, days = None, 30
    if act in ID_ACTIONS:
        parts = t.split()
        try:
            target = int(parts[0])
            if act == "grant" and len(parts) > 1:
                days = int(parts[1])
        except (ValueError, IndexError):
            return await m.answer("❌ Format noto'g'ri. ID raqam bo'lsin. Bekor qilish: /cancel")
        if not 1 <= days <= 3650:
            return await m.answer("❌ Kunlar soni 1 dan 3650 gacha bo'lsin.")
    result = "✅ Bajarildi"

    if act == "grant":
        until = extend(target, days)
        await safe_send(m.bot, target, f"✅ Sizga obuna berildi: {fmt(until)} gacha.", reply_markup=menu(target))
        result = f"✅ Obuna {fmt(until)} gacha berildi."
    elif act == "revoke":
        run("UPDATE users SET paid_until=0 WHERE id=?", (target,))
    elif act == "ban":
        if is_staff(target):
            result = "❌ Xodimni ban qilib bo'lmaydi"
        else:
            run("INSERT OR IGNORE INTO users(id, joined) VALUES(?,?)", (target, int(time.time())))
            run("UPDATE users SET banned=1 WHERE id=?", (target,))
    elif act == "unban":
        run("UPDATE users SET banned=0 WHERE id=?", (target,))
    elif act == "find":
        u = get("SELECT * FROM users WHERE id=?", (target,))
        if not u:
            result = "Topilmadi"
        else:
            sub = fmt(u["paid_until"]) + " gacha" if u["paid_until"] > time.time() else "yo'q"
            result = (
                f"🆔 {u['id']}\n👤 {u['name']} (@{u['username'] or '-'})\n💎 Obuna: {sub}\n"
                f"🚫 Ban: {'ha' if u['banned'] else 'yoq'}\n🎚 Daraja: {u['level']}\n"
                f"Rol: {ROLE_LABEL.get(role(target), 'o`quvchi')}"
            )
    elif act in ("addadmin", "addowner", "addteacher"):
        new = {"addadmin": "admin", "addowner": "owner", "addteacher": "teacher"}[act]
        cur = role(target)
        if cur == "owner" and new != "owner":
            result = "ℹ️ Bu foydalanuvchi ega, rolini pasaytirib bo'lmaydi"
        elif cur == "admin" and new == "teacher":
            result = "ℹ️ Bu foydalanuvchi allaqachon admin"
        else:
            run("INSERT OR REPLACE INTO staff(id, role) VALUES(?,?)", (target, new))
            await safe_send(
                m.bot,
                target,
                f"{ROLE_LABEL[new]} sifatida tayinlandingiz. Menyuni yangilash uchun /start yuboring.",
                reply_markup=menu(target),
            )
    elif act == "rmstaff":
        r = role(target)
        if target == OWNER_ID:
            result = "❌ Asosiy egani o'chirib bo'lmaydi"
        elif r is None:
            result = "Bunday xodim yo'q"
        elif r == "owner" and uid != OWNER_ID:
            result = "❌ Egani faqat asosiy ega o'chira oladi"
        elif r == "admin" and not is_owner(uid):
            result = "❌ Adminni faqat ega o'chira oladi"
        else:
            run("DELETE FROM staff WHERE id=?", (target,))
    elif act in PRICE_ACTIONS:
        if not t.isdigit():
            return await m.answer("❌ Faqat raqam yuboring.")
        set_setting(f"price_{PRICE_ACTIONS[act]}", t)
    elif act == "climit":
        if not t.isdigit():
            return await m.answer("❌ Faqat raqam yuboring.")
        set_setting("chat_limit", t)
    elif act == "card":
        set_setting("card", t)
    elif act == "bc":
        await state.clear()
        users = rows("SELECT id FROM users WHERE banned=0")
        await m.answer(f"📢 Yuborilmoqda ({len(users)} ta)...")
        ok = 0
        for u in users:
            if await safe_send(m.bot, u["id"], t):
                ok += 1
            await asyncio.sleep(0.05)
        return await m.answer(f"✅ Yuborildi: {ok}/{len(users)}", reply_markup=admin_kb(uid))

    await state.clear()
    await m.answer(result, reply_markup=admin_kb(uid))


@router.message(Command("debug"))
async def debug_cmd(m: Message):
    if is_admin(m.from_user.id):
        await m.answer(f"🐞 Oxirgi AI xatosi:\n\n{LAST_ERROR['text']}\n\nModel: {GEMINI_MODEL}")


# ---------- SAVOL-JAVOB (erkin chat, AI) ----------
HISTORY = {}


@router.message(F.text, ~F.text.startswith("/"))
async def chat(m: Message, state: FSMContext):
    uid = m.from_user.id
    ensure_user(m.from_user)
    if not has_access(uid):
        return await m.answer(pay_prompt(), reply_markup=plans_kb())
    if not chat_ok(uid):
        return await m.answer("⏳ Bugungi savol-javob limiti tugadi. Ertaga davom etamiz.")
    level = get("SELECT level FROM users WHERE id=?", (uid,))["level"]
    hist = HISTORY.get(uid, [])
    wait = await m.answer("⏳ ...")
    res = await ask_ai(chat_prompt(level, hist, m.text))
    if not res:
        return await wait.edit_text("⚠️ AI vaqtincha ishlamadi. Birozdan keyin qayta yozing.")
    chat_use(uid)
    HISTORY[uid] = (hist + [("User", m.text[:500]), ("Assistant", res[:500])])[-8:]
    await wait.edit_text(res[:4000])


# ---------- ESLATMA (obuna tugashidan 24 soat oldin) ----------
async def reminder_loop(bot):
    while True:
        try:
            now = int(time.time())
            due = rows(
                "SELECT id, paid_until FROM users WHERE paid_until>? AND paid_until<=? "
                "AND sub_days>=7 AND reminded<>paid_until",
                (now, now + 86400),
            )
            for u in due:
                ok = await safe_send(
                    bot,
                    u["id"],
                    f"⏰ Obunangiz {fmt(u['paid_until'])} da tugaydi. Davom etish uchun tarifni tanlang 👇",
                    reply_markup=plans_kb(),
                )
                if ok:
                    run("UPDATE users SET reminded=paid_until WHERE id=?", (u["id"],))
        except Exception:
            logging.exception("Eslatma xatosi")
        await asyncio.sleep(3600)


# ---------- ISHGA TUSHIRISH ----------
async def main():
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(BanMiddleware())
    dp.callback_query.outer_middleware(BanMiddleware())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    reminder = asyncio.create_task(reminder_loop(bot))
    logging.info("Bot ishga tushdi")
    try:
        await dp.start_polling(bot)
    finally:
        reminder.cancel()


if __name__ == "__main__":
    asyncio.run(main())
