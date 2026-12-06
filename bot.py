import asyncio
import logging
import os
import random
import sqlite3
import time
from datetime import date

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
DEFAULT_PRICE = os.getenv("PRICE", "5000")
DEFAULT_CARD = os.getenv("CARD", "")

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
"""
)
for col in ("lang TEXT DEFAULT 'uz'", "chats_today INTEGER DEFAULT 0", "chats_day TEXT DEFAULT ''"):
    try:
        db.execute(f"ALTER TABLE users ADD COLUMN {col}")
    except sqlite3.OperationalError:
        pass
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


def role(uid):
    r = get("SELECT role FROM staff WHERE id=?", (uid,))
    return r["role"] if r else None


def is_staff(uid):
    return role(uid) is not None


def is_owner(uid):
    return role(uid) == "owner"


def ensure_user(u):
    run(
        "INSERT OR IGNORE INTO users(id, name, username, joined) VALUES(?,?,?,?)",
        (u.id, u.full_name, u.username or "", int(time.time())),
    )
    run("UPDATE users SET name=?, username=? WHERE id=?", (u.full_name, u.username or "", u.id))


def has_access(uid):
    if is_staff(uid):
        return True
    r = get("SELECT paid FROM users WHERE id=?", (uid,))
    return bool(r and r["paid"])


def quota_used(uid):
    u = get("SELECT tasks_today, last_day FROM users WHERE id=?", (uid,))
    if not u or u["last_day"] != str(date.today()):
        return 0
    return u["tasks_today"]


def quota_ok(uid):
    if is_staff(uid):
        return True
    return quota_used(uid) < int(setting("daily_limit", "10"))


def quota_use(uid):
    run(
        "UPDATE users SET tasks_today=?, last_day=?, total_tasks=total_tasks+1 WHERE id=?",
        (quota_used(uid) + 1, str(date.today()), uid),
    )


def chat_used(uid):
    u = get("SELECT chats_today, chats_day FROM users WHERE id=?", (uid,))
    if not u or u["chats_day"] != str(date.today()):
        return 0
    return u["chats_today"]


def chat_ok(uid):
    if is_staff(uid):
        return True
    return chat_used(uid) < int(setting("chat_limit", "30"))


def chat_use(uid):
    run("UPDATE users SET chats_today=?, chats_day=? WHERE id=?", (chat_used(uid) + 1, str(date.today()), uid))


# ---------- AI ----------
ai = genai.Client(api_key=GEMINI_API_KEY)
TASK_TYPES = [
    "a grammar fill-in-the-blank exercise (3 sentences)",
    "translate 3 short sentences from Uzbek into English",
    "write 2-3 sentences in English about a given everyday topic",
    "a vocabulary exercise: use 3 given words in sentences",
    "correct the mistakes in a short English text (2-3 sentences)",
    "a short reading mini-text (3 sentences) with 2 questions",
]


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


LANG_NAME = {"uz": "Uzbek (Latin script)", "en": "English"}


def task_prompt(level, lang="uz"):
    return (
        f"You are an English teacher. Create ONE task for a {level} level learner: "
        f"{random.choice(TASK_TYPES)}. Write the task in English with a one-line "
        f"instruction in {LANG_NAME[lang]}. Do NOT include the answer. Plain text only, no markdown."
    )


def check_prompt(level, task, answer, lang="uz"):
    return (
        f"You are a friendly English teacher. Student level: {level}.\n"
        f"TASK:\n{task}\n\nSTUDENT ANSWER:\n{answer}\n\n"
        f"Check the answer. Reply in {LANG_NAME[lang]}: say if it is correct, list mistakes, "
        "give the corrected version in English and a short explanation. "
        "Max 120 words. Plain text only, no markdown."
    )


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
BTN_TASK = "📝 Yangi topshiriq"
BTN_LEVEL = "🎚 Daraja"
BTN_STATS = "📊 Mening natijam"
BTN_LANG = "🌐 Til"
BTN_ADMIN = "🛠 Admin panel"
LEVELS = ["A1", "A2", "B1", "B2", "C1"]


def menu(uid):
    kb = [
        [KeyboardButton(text=BTN_TASK)],
        [KeyboardButton(text=BTN_LEVEL), KeyboardButton(text=BTN_LANG)],
        [KeyboardButton(text=BTN_STATS)],
    ]
    if is_staff(uid):
        kb.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def ikb(rows_):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows_]
    )


OWNER_ONLY = {"addadmin", "rmadmin", "addowner", "list"}
ID_ACTIONS = {"grant", "revoke", "ban", "unban", "find", "addadmin", "rmadmin", "addowner"}
PROMPTS = {
    "grant": "✅ Ruxsat beriladigan foydalanuvchi ID sini yuboring:",
    "revoke": "⛔ Ruxsati olinadigan foydalanuvchi ID sini yuboring:",
    "ban": "🚫 Ban qilinadigan foydalanuvchi ID sini yuboring:",
    "unban": "♻️ Bandan chiqariladigan foydalanuvchi ID sini yuboring:",
    "find": "🔎 Foydalanuvchi ID sini yuboring:",
    "addadmin": "➕ Yangi admin ID sini yuboring:",
    "rmadmin": "➖ O'chiriladigan admin ID sini yuboring:",
    "addowner": "👑 Yangi ega ID sini yuboring:",
    "bc": "📢 Hammaga yuboriladigan xabar matnini yuboring:",
    "price": "💰 Yangi narxni (so'mda, faqat raqam) yuboring:",
    "card": "💳 Karta raqami va egasining ismini yuboring:",
    "limit": "🔢 Kunlik topshiriq limitini (raqam) yuboring:",
    "climit": "💬 Kunlik chat (savol-javob) limitini (raqam) yuboring:",
}


def admin_kb(uid):
    r = [
        [("📊 Statistika", "a:stats"), ("📢 Xabar yuborish", "a:bc")],
        [("✅ Ruxsat berish", "a:grant"), ("⛔ Ruxsatni olish", "a:revoke")],
        [("🚫 Ban", "a:ban"), ("♻️ Unban", "a:unban")],
        [("💰 Narx", "a:price"), ("💳 Karta", "a:card")],
        [("🔢 Topshiriq limiti", "a:limit"), ("💬 Chat limiti", "a:climit")],
        [("🔎 Foydalanuvchi", "a:find")],
    ]
    if is_owner(uid):
        r += [
            [("➕ Admin qo'shish", "a:addadmin"), ("➖ Admin o'chirish", "a:rmadmin")],
            [("👑 Ega qo'shish", "a:addowner"), ("📋 Adminlar", "a:list")],
        ]
    return ikb(r)


def stats_text():
    users = get("SELECT COUNT(*) c FROM users")["c"]
    paid = get("SELECT COUNT(*) c FROM users WHERE paid=1")["c"]
    banned = get("SELECT COUNT(*) c FROM users WHERE banned=1")["c"]
    pending = get("SELECT COUNT(*) c FROM payments WHERE status='pending'")["c"]
    tasks = get("SELECT COALESCE(SUM(total_tasks),0) c FROM users")["c"]
    inc = get("SELECT COALESCE(SUM(amount),0) c FROM payments WHERE status='approved'")["c"]
    return (
        "📊 Statistika\n\n"
        f"👥 Foydalanuvchilar: {users}\n💎 To'lagan: {paid}\n🚫 Banlangan: {banned}\n"
        f"⏳ Kutilayotgan to'lovlar: {pending}\n📝 Berilgan topshiriqlar: {tasks}\n"
        f"💰 Tasdiqlangan tushum: {inc} so'm\n\n"
        f"Narx: {setting('price', DEFAULT_PRICE)} so'm | Kunlik limit: {setting('daily_limit', '10')}"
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


class Task(StatesGroup):
    answer = State()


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


# ---------- FOYDALANUVCHI ----------
def pay_prompt():
    return (
        "👋 Salom! Bu inglizcha AI topshiriq boti.\n\n"
        "Daraja bo'yicha topshiriq beradi, javobingizni tekshiradi va savollaringizga o'zbek yoki ingliz tilida javob beradi.\n\n"
        f"💰 Kirish narxi: {setting('price', DEFAULT_PRICE)} so'm (bir martalik)."
    )


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    if has_access(m.from_user.id):
        await m.answer("👋 Xush kelibsiz! Istalgan savolni o'zbek yoki ingliz tilida yozing yoki menyudan tanlang.", reply_markup=menu(m.from_user.id))
    else:
        await m.answer(pay_prompt(), reply_markup=ikb([[("💳 To'lov qilish", "pay")]]))


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=menu(m.from_user.id) if has_access(m.from_user.id) else None)


@router.callback_query(F.data == "pay")
async def pay_start(c: CallbackQuery, state: FSMContext):
    await c.answer()
    card = setting("card", DEFAULT_CARD) or "Karta raqami hali kiritilmagan, admin bilan bog'laning."
    await state.set_state(Pay.receipt)
    await c.message.answer(
        f"💳 To'lov\n\nSumma: {setting('price', DEFAULT_PRICE)} so'm\nKarta: {card}\n\n"
        "To'lovni qiling va chek (skrinshot) rasmini shu yerga yuboring.\nBekor qilish: /cancel"
    )


@router.message(Pay.receipt, F.photo)
async def got_receipt(m: Message, state: FSMContext):
    ensure_user(m.from_user)
    amount = int(setting("price", DEFAULT_PRICE))
    cur = run(
        "INSERT INTO payments(user_id, file_id, amount, created) VALUES(?,?,?,?)",
        (m.from_user.id, m.photo[-1].file_id, amount, int(time.time())),
    )
    pid = cur.lastrowid
    caption = (
        f"💳 Yangi to'lov #{pid}\n👤 {m.from_user.full_name} "
        f"(@{m.from_user.username or '-'})\n🆔 {m.from_user.id}\n💰 {amount} so'm"
    )
    kb = ikb([[("✅ Tasdiqlash", f"ok:{pid}"), ("❌ Rad etish", f"no:{pid}")]])
    for s in rows("SELECT id FROM staff"):
        try:
            await m.bot.send_photo(s["id"], m.photo[-1].file_id, caption=caption, reply_markup=kb)
        except Exception:
            pass
    await state.clear()
    await m.answer("⏳ Chek adminga yuborildi. Tasdiqlangach xabar keladi.")


@router.message(Pay.receipt)
async def receipt_wrong(m: Message):
    await m.answer("📸 Iltimos, chek rasmini yuboring. Bekor qilish: /cancel")


@router.callback_query(F.data.regexp(r"^(ok|no):\d+$"))
async def pay_decision(c: CallbackQuery):
    if not is_staff(c.from_user.id):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    act, pid = c.data.split(":")
    p = get("SELECT * FROM payments WHERE id=?", (int(pid),))
    if not p or p["status"] != "pending":
        return await c.answer("Bu to'lov allaqachon ko'rib chiqilgan", show_alert=True)
    if act == "ok":
        run("UPDATE payments SET status='approved' WHERE id=?", (p["id"],))
        run("UPDATE users SET paid=1 WHERE id=?", (p["user_id"],))
        await safe_send(c.bot, p["user_id"], "✅ To'lov tasdiqlandi! Endi botdan foydalanishingiz mumkin.", reply_markup=menu(p["user_id"]))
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


@router.message(F.text == BTN_LEVEL)
async def level_menu(m: Message, state: FSMContext):
    await state.clear()
    if not has_access(m.from_user.id):
        return await m.answer(pay_prompt(), reply_markup=ikb([[("💳 To'lov qilish", "pay")]]))
    u = get("SELECT level FROM users WHERE id=?", (m.from_user.id,))
    await m.answer(f"🎚 Hozirgi darajangiz: {u['level']}\nYangisini tanlang:", reply_markup=ikb([[(l, f"lvl:{l}") for l in LEVELS]]))


@router.callback_query(F.data.startswith("lvl:"))
async def level_set(c: CallbackQuery):
    lvl = c.data.split(":")[1]
    if lvl in LEVELS:
        run("UPDATE users SET level=? WHERE id=?", (lvl, c.from_user.id))
        await c.message.edit_text(f"✅ Daraja: {lvl}")
    await c.answer()


@router.message(F.text == BTN_STATS)
async def my_stats(m: Message, state: FSMContext):
    await state.clear()
    u = get("SELECT * FROM users WHERE id=?", (m.from_user.id,))
    if not u:
        return
    left = "cheksiz" if is_staff(m.from_user.id) else max(0, int(setting("daily_limit", "10")) - quota_used(m.from_user.id))
    await m.answer(f"📊 Natijangiz\n\n🎚 Daraja: {u['level']}\n📝 Bajarilgan topshiriqlar: {u['total_tasks']}\n⏳ Bugun qolgan: {left}")


@router.message(F.text == BTN_TASK)
async def new_task(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    uid = m.from_user.id
    if not has_access(uid):
        return await m.answer(pay_prompt(), reply_markup=ikb([[("💳 To'lov qilish", "pay")]]))
    if not quota_ok(uid):
        return await m.answer("⏳ Bugungi limit tugadi. Ertaga qayta urinib ko'ring.")
    u = get("SELECT level, lang FROM users WHERE id=?", (uid,))
    level, lang = u["level"], u["lang"] or "uz"
    wait = await m.answer("⏳ Topshiriq tayyorlanmoqda...")
    task = await ask_ai(task_prompt(level, lang))
    if not task:
        return await wait.edit_text("⚠️ AI vaqtincha ishlamadi. Birozdan keyin qayta urinib ko'ring.")
    await state.set_state(Task.answer)
    await state.update_data(task=task, level=level, lang=lang)
    await wait.edit_text(f"📝 Topshiriq ({level}):\n\n{task}\n\n✍️ Javobingizni yozing. Bekor qilish: /cancel")


@router.message(Task.answer, F.text)
async def check_answer(m: Message, state: FSMContext):
    data = await state.get_data()
    wait = await m.answer("⏳ Tekshirilmoqda...")
    res = await ask_ai(check_prompt(data["level"], data["task"], m.text, data.get("lang", "uz")))
    if not res:
        return await wait.edit_text("⚠️ AI vaqtincha ishlamadi. Javobingizni qayta yuboring.")
    quota_use(m.from_user.id)
    await state.clear()
    await wait.edit_text(f"✅ Natija:\n\n{res}")
    await m.answer("Yana topshiriq olish uchun tugmani bosing 👇", reply_markup=menu(m.from_user.id))


@router.message(F.text == BTN_LANG)
async def lang_menu(m: Message, state: FSMContext):
    await state.clear()
    if not has_access(m.from_user.id):
        return await m.answer(pay_prompt(), reply_markup=ikb([[("💳 To'lov qilish", "pay")]]))
    u = get("SELECT lang FROM users WHERE id=?", (m.from_user.id,))
    cur = "English" if (u and u["lang"] == "en") else "O'zbekcha"
    await m.answer(
        f"🌐 Tushuntirish tili / Explanation language: {cur}\n(Topshiriq va tekshiruv shu tilda bo'ladi.)",
        reply_markup=ikb([[("🇺🇿 O'zbekcha", "lang:uz"), ("🇬🇧 English", "lang:en")]]),
    )


@router.callback_query(F.data.startswith("lang:"))
async def lang_set(c: CallbackQuery):
    l = c.data.split(":")[1]
    if l in LANG_NAME:
        run("UPDATE users SET lang=? WHERE id=?", (l, c.from_user.id))
        await c.message.edit_text("✅ Til: " + ("O'zbekcha" if l == "uz" else "English"))
    await c.answer()


# ---------- ADMIN PANEL ----------
@router.message(Command("admin"))
@router.message(F.text == BTN_ADMIN)
async def admin_panel(m: Message, state: FSMContext):
    if not is_staff(m.from_user.id):
        return
    await state.clear()
    await m.answer("🛠 Admin panel", reply_markup=admin_kb(m.from_user.id))


@router.callback_query(F.data.startswith("a:"))
async def admin_cb(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not is_staff(uid):
        return await c.answer("Ruxsat yo'q", show_alert=True)
    act = c.data[2:]
    if act in OWNER_ONLY and not is_owner(uid):
        return await c.answer("Faqat ega uchun", show_alert=True)
    await c.answer()
    if act == "stats":
        return await c.message.answer(stats_text())
    if act == "list":
        lines = [f"{'👑 Ega' if s['role'] == 'owner' else '🛡 Admin'}: {s['id']}" for s in rows("SELECT * FROM staff ORDER BY role")]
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
    if not is_staff(uid) or (act in OWNER_ONLY and not is_owner(uid)):
        return await state.clear()
    t = m.text.strip()
    target = None
    if act in ID_ACTIONS:
        try:
            target = int(t)
        except ValueError:
            return await m.answer("❌ Faqat raqamli ID yuboring. Bekor qilish: /cancel")
    result = "✅ Bajarildi"

    if act == "grant":
        run("INSERT OR IGNORE INTO users(id, joined) VALUES(?,?)", (target, int(time.time())))
        run("UPDATE users SET paid=1 WHERE id=?", (target,))
        await safe_send(m.bot, target, "✅ Sizga botdan foydalanish ruxsati berildi!", reply_markup=menu(target))
    elif act == "revoke":
        run("UPDATE users SET paid=0 WHERE id=?", (target,))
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
        result = (
            "Topilmadi"
            if not u
            else f"🆔 {u['id']}\n👤 {u['name']} (@{u['username'] or '-'})\n💎 To'lagan: {'ha' if u['paid'] else 'yoq'}\n"
            f"🚫 Ban: {'ha' if u['banned'] else 'yoq'}\n🎚 Daraja: {u['level']}\n📝 Topshiriqlar: {u['total_tasks']}"
        )
    elif act == "addadmin":
        run("INSERT INTO staff(id, role) VALUES(?, 'admin') ON CONFLICT(id) DO NOTHING", (target,))
        await safe_send(m.bot, target, "🛡 Siz admin qilib tayinlandingiz. /admin buyrug'ini yuboring.")
    elif act == "addowner":
        run("INSERT OR REPLACE INTO staff(id, role) VALUES(?, 'owner')", (target,))
        await safe_send(m.bot, target, "👑 Siz ega qilib tayinlandingiz. /admin buyrug'ini yuboring.")
    elif act == "rmadmin":
        r = role(target)
        if target == OWNER_ID:
            result = "❌ Asosiy egani o'chirib bo'lmaydi"
        elif r == "owner" and uid != OWNER_ID:
            result = "❌ Egani faqat asosiy ega o'chira oladi"
        elif r is None:
            result = "Bunday xodim yo'q"
        else:
            run("DELETE FROM staff WHERE id=?", (target,))
    elif act == "price":
        if not t.isdigit():
            return await m.answer("❌ Faqat raqam yuboring.")
        set_setting("price", t)
    elif act == "limit":
        if not t.isdigit():
            return await m.answer("❌ Faqat raqam yuboring.")
        set_setting("daily_limit", t)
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
    if is_staff(m.from_user.id):
        await m.answer(f"🐞 Oxirgi AI xatosi:\n\n{LAST_ERROR['text']}\n\nModel: {GEMINI_MODEL}")


# ---------- SAVOL-JAVOB (erkin chat) ----------
HISTORY = {}


@router.message(F.text, ~F.text.startswith("/"))
async def chat(m: Message, state: FSMContext):
    uid = m.from_user.id
    ensure_user(m.from_user)
    if not has_access(uid):
        return await m.answer(pay_prompt(), reply_markup=ikb([[("💳 To'lov qilish", "pay")]]))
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


# ---------- ISHGA TUSHIRISH ----------
async def main():
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(BanMiddleware())
    dp.callback_query.outer_middleware(BanMiddleware())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Bot ishga tushdi")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
