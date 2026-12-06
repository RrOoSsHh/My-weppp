"""
بوت قفل الأقسام - إدارة المجموعات والقروبات من خاص البوت

التثبيت:   pip install "python-telegram-bot>=21"
التشغيل:   BOT_TOKEN=xxxx python lock_bot.py

متغيرات اختيارية:
  ALLOWED_USER_IDS=111,222   لو تبي البوت خاص بأشخاص محددين (فاضي = مفتوح للكل)
  DB_PATH=bot.db             مكان ملف قاعدة البيانات

الفكرة:
  - كل مستخدم ينشئ مجموعات من خاص البوت (/start).
  - كل مجموعة تحتوي أقسام (قروبات تيليغرام)، والمجموعات مستقلة عن بعض.
  - داخل أي قسم، الأدمن يكتب /alert فينقفل باقي أقسام نفس المجموعة بس.

الأوامر داخل القروبات (لأدمنز القروب):
  /alert نص الأمر                      قفل باقي أقسام المجموعة بالمدة الافتراضية
  /alert 10 نص الأمر                   قفل 10 دقايق
  /alert 0 نص الأمر                    قفل لين /unlock
  /alert 10 -سوالف نص الأمر            قفل الكل ما عدا قسم اسمه سوالف
  /alert 10 +انستقرام +تيك نص الأمر    قفل الانستقرام والتيك بس
  /unlock                              فك القفل
  /status                              مين ضغط "تم"
(الخيارات + و - تجي قبل النص مباشرة، والمسافة في اسم القسم تصير _ )
"""
import asyncio
import logging
import os
import sqlite3
import time

from telegram import (
    InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, KeyboardButton,
    KeyboardButtonRequestChat, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
    ContextTypes, MessageHandler, filters,
)

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("BOT_TOKEN", "9064451315:AAH-87epSOprUBDwIPilkhAym_oVzyAS_jc")
DB_PATH = os.getenv("DB_PATH", "bot.db")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}
MINUTE_OPTIONS = [5, 10, 30, 60, 120]

# ================================================================ قاعدة البيانات
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS sets(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        default_minutes INTEGER NOT NULL DEFAULT 30
    );
    CREATE TABLE IF NOT EXISTS groups(
        chat_id INTEGER PRIMARY KEY,
        set_id INTEGER NOT NULL REFERENCES sets(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        title TEXT,
        exempt INTEGER NOT NULL DEFAULT 0,
        pos INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS locks(
        chat_id INTEGER PRIMARY KEY,
        set_id INTEGER NOT NULL,
        alert_id INTEGER NOT NULL,
        msg_id INTEGER,
        until REAL
    );
    CREATE TABLE IF NOT EXISTS acks(
        set_id INTEGER NOT NULL,
        alert_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        name TEXT,
        PRIMARY KEY(set_id, alert_id, user_id)
    );
    """
)
db.commit()


def sel(sql, *a):
    return db.execute(sql, a).fetchall()


def sel1(sql, *a):
    return db.execute(sql, a).fetchone()


def run(sql, *a):
    cur = db.execute(sql, a)
    db.commit()
    return cur


def get_set(sid):
    return sel1("SELECT * FROM sets WHERE id=?", sid)


def user_sets(uid):
    return sel("SELECT * FROM sets WHERE owner_id=? ORDER BY id", uid)


def set_groups(sid):
    return sel("SELECT * FROM groups WHERE set_id=? ORDER BY pos", sid)


def get_group(cid):
    return sel1("SELECT * FROM groups WHERE chat_id=?", cid)


def set_locks(sid):
    return sel("SELECT * FROM locks WHERE set_id=?", sid)


def owned(sid, uid):
    s = get_set(sid)
    return s if s and s["owner_id"] == uid else None


def make_key(name: str) -> str:
    return name.strip().replace(" ", "_").lstrip("+-")


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def allowed(uid: int) -> bool:
    return not ALLOWED or uid in ALLOWED


# ================================================================ محرك القفل
locked_chats: dict = {}   # chat_id -> set_id
tasks: dict = {}          # set_id -> asyncio.Task
_admin_cache: dict = {}   # chat_id -> (time, {ids})


async def chat_admins(bot, chat_id: int) -> set:
    now = time.time()
    c = _admin_cache.get(chat_id)
    if c and now - c[0] < 60:
        return c[1]
    try:
        ids = {a.user.id for a in await bot.get_chat_administrators(chat_id)}
        _admin_cache[chat_id] = (now, ids)
        return ids
    except Exception as e:
        logging.warning("get admins failed %s: %s", chat_id, e)
        return c[1] if c else set()


def ack_kb(sid, aid, n):
    label = "تم" if n == 0 else f"تم ({n})"
    return Kb([[Btn(label, callback_data=f"ack:{sid}:{aid}")]])


async def release_set(bot, sid: int, notify: bool = True):
    t = tasks.pop(sid, None)
    if t and t is not asyncio.current_task() and not t.done():
        t.cancel()
    for r in set_locks(sid):
        if r["msg_id"]:
            try:
                await bot.unpin_chat_message(r["chat_id"], message_id=r["msg_id"])
            except Exception as e:
                logging.warning("unpin failed %s: %s", r["chat_id"], e)
            try:
                await bot.edit_message_reply_markup(r["chat_id"], r["msg_id"], reply_markup=None)
            except Exception:
                pass
        if notify:
            try:
                await bot.send_message(r["chat_id"], "انفتح القروب، تقدرون تكتبون عادي.")
            except Exception as e:
                logging.warning("notify failed %s: %s", r["chat_id"], e)
        locked_chats.pop(r["chat_id"], None)
    run("DELETE FROM locks WHERE set_id=?", sid)
    run("DELETE FROM acks WHERE set_id=?", sid)


async def auto_unlock(bot, sid: int, aid: int, delay: float):
    try:
        await asyncio.sleep(max(delay, 0))
        if sel1("SELECT 1 FROM locks WHERE set_id=? AND alert_id=?", sid, aid):
            await release_set(bot, sid)
    except asyncio.CancelledError:
        pass


def schedule(bot, sid, aid, delay):
    tasks[sid] = asyncio.create_task(auto_unlock(bot, sid, aid, delay))


async def detach_group(bot, chat_id: int):
    r = sel1("SELECT * FROM locks WHERE chat_id=?", chat_id)
    if r and r["msg_id"]:
        try:
            await bot.unpin_chat_message(chat_id, message_id=r["msg_id"])
        except Exception:
            pass
        try:
            await bot.edit_message_reply_markup(chat_id, r["msg_id"], reply_markup=None)
        except Exception:
            pass
    run("DELETE FROM locks WHERE chat_id=?", chat_id)
    locked_chats.pop(chat_id, None)
    run("DELETE FROM groups WHERE chat_id=?", chat_id)


# ================================================================ أوامر القروبات
async def group_ctx(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """يرجع (القسم، هل الأدمن مخفي) لو القروب مربوط والمرسل أدمن، وإلا None."""
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    g = get_group(chat.id)
    if not g or not msg:
        return None
    anon = bool(msg.sender_chat and msg.sender_chat.id == chat.id)
    if anon or (user and user.id in await chat_admins(context.bot, chat.id)):
        return g, anon
    return None


async def alert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ctx = await group_ctx(update, context)
    if not ctx:
        return
    g, anon = ctx
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    sid = g["set_id"]
    s = get_set(sid)
    groups = set_groups(sid)
    keys = {make_key(x["name"]) for x in groups}
    exempt = {make_key(x["name"]) for x in groups if x["exempt"]}

    args = list(context.args)
    minutes = s["default_minutes"]
    only, skip = set(), set(exempt)
    i = 0
    if args and args[0].isdigit():
        minutes = int(args[0])
        i = 1
    while i < len(args) and args[i][:1] in ("+", "-") and args[i][1:] in keys:
        (only if args[i][0] == "+" else skip).add(args[i][1:])
        i += 1
    text = " ".join(args[i:])
    if not text and msg.reply_to_message:
        text = msg.reply_to_message.text or msg.reply_to_message.caption or ""
    if not text:
        await msg.reply_text("اكتب الأمر بعد /alert أو سوّ ريبلاي على رسالة.")
        return

    others = [x for x in groups if x["chat_id"] != chat.id]
    if only:
        targets = [x for x in others if make_key(x["name"]) in only]
    else:
        targets = [x for x in others if make_key(x["name"]) not in skip]
    if not targets:
        await msg.reply_text("ما فيه أقسام تنقفل بهالخيارات.")
        return

    await release_set(context.bot, sid, notify=False)

    aid = int(time.time())
    until = time.time() + minutes * 60 if minutes else None
    sender = "الإدارة" if anon else (f"@{user.username}" if user.username else user.full_name)
    link = f"https://t.me/c/{str(chat.id)[4:]}/{msg.message_id}"
    duration = f"المدة: {minutes} دقيقة\n" if minutes else ""
    body = (
        f"<b>القروب مقفل مؤقتاً</b>\n"
        f"روحوا لقسم <b>{esc(g['name'])}</b>، فيه أمر من {esc(sender)}:\n\n"
        f"{esc(text)}\n\n"
        f"{duration}"
        f"<a href=\"{link}\">اضغط هنا للذهاب للرسالة</a>\n"
        f"ولا تنسون تضغطون «تم» بعد ما تروحون."
    )

    done, failed = [], []
    for x in targets:
        gid = x["chat_id"]
        try:
            sent = await context.bot.send_message(
                gid, body, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True, reply_markup=ack_kb(sid, aid, 0),
            )
        except Exception as e:
            logging.warning("send failed %s: %s", gid, e)
            failed.append(x["name"])
            continue
        run("INSERT OR REPLACE INTO locks(chat_id,set_id,alert_id,msg_id,until) VALUES(?,?,?,?,?)",
            gid, sid, aid, sent.message_id, until)
        locked_chats[gid] = sid
        done.append(x["name"])
        try:
            await context.bot.pin_chat_message(gid, sent.message_id, disable_notification=True)
        except Exception as e:
            logging.warning("pin failed %s: %s", gid, e)

    if not done:
        await msg.reply_text("ما قدرت أرسل لأي قسم. تأكد إن البوت أدمن فيها.")
        return
    if minutes:
        schedule(context.bot, sid, aid, minutes * 60)

    reply = f"تم قفل {len(done)} قسم" + (f" لمدة {minutes} دقيقة." if minutes else " لين تكتب /unlock.")
    if failed:
        reply += "\nما قدرت أرسل لـ: " + "، ".join(failed)
    await msg.reply_text(reply)


async def unlock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ctx = await group_ctx(update, context)
    if not ctx:
        return
    sid = ctx[0]["set_id"]
    if not set_locks(sid):
        await update.effective_message.reply_text("ما فيه قفل شغال حالياً.")
        return
    await release_set(context.bot, sid)
    await update.effective_message.reply_text("تم فتح كل أقسام المجموعة.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ctx = await group_ctx(update, context)
    if not ctx:
        return
    sid = ctx[0]["set_id"]
    locks = set_locks(sid)
    if not locks:
        await update.effective_message.reply_text("ما فيه قفل شغال حالياً.")
        return
    aid = locks[0]["alert_id"]
    names = [r["name"] for r in sel("SELECT name FROM acks WHERE set_id=? AND alert_id=?", sid, aid)]
    shown = "\n".join(f"- {esc(n)}" for n in names[:50]) or "ما أحد ضغط للحين."
    await update.effective_message.reply_text(
        f"المقفل: {len(locks)} قسم\nضغطوا «تم»: {len(names)}\n\n{shown}",
        parse_mode=ParseMode.HTML,
    )


async def group_only(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("هالأمر يشتغل داخل القروبات بس. هنا اكتب /start.")


async def ack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, sid, aid = q.data.split(":")
        sid, aid = int(sid), int(aid)
    except ValueError:
        await q.answer()
        return
    if not sel1("SELECT 1 FROM locks WHERE set_id=? AND alert_id=?", sid, aid):
        await q.answer("انتهى هذا الأمر.")
        return
    u = q.from_user
    cur = run("INSERT OR IGNORE INTO acks(set_id,alert_id,user_id,name) VALUES(?,?,?,?)",
              sid, aid, u.id, u.full_name)
    if cur.rowcount == 0:
        await q.answer("مسجّل من قبل.")
        return
    await q.answer("تم تسجيلك.")
    n = sel1("SELECT COUNT(*) c FROM acks WHERE set_id=? AND alert_id=?", sid, aid)["c"]
    kb = ack_kb(sid, aid, n)
    for r in set_locks(sid):
        try:
            await context.bot.edit_message_reply_markup(r["chat_id"], r["msg_id"], reply_markup=kb)
        except Exception:
            pass


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or chat.id not in locked_chats:
        return
    if msg.sender_chat and msg.sender_chat.id == chat.id:   # أدمن مخفي
        return
    user = update.effective_user
    if user and user.id in await chat_admins(context.bot, chat.id):
        return
    try:
        await msg.delete()
    except Exception as e:
        logging.warning("delete failed: %s", e)


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.my_chat_member
    chat = m.chat
    if chat.type == "private":
        return
    old, new = m.old_chat_member.status, m.new_chat_member.status
    if new in ("left", "kicked"):
        g = get_group(chat.id)
        if g:
            s = get_set(g["set_id"])
            await detach_group(context.bot, chat.id)
            if s:
                try:
                    await context.bot.send_message(
                        s["owner_id"], f"البوت طلع من قسم «{g['name']}» وانشال من مجموعة «{s['name']}».")
                except Exception:
                    pass
        return
    # بوت انضاف لقروب جديد بواسطة شخص غير مسموح له (لو البوت خاص)
    if old in ("left", "kicked") and new in ("member", "administrator"):
        if ALLOWED and m.from_user.id not in ALLOWED:
            try:
                await context.bot.leave_chat(chat.id)
            except Exception:
                pass


# ================================================================ واجهة الخاص
HELP = (
    "<b>طريقة الاستخدام</b>\n\n"
    "1. أنشئ مجموعة من القائمة.\n"
    "2. أضف البوت لقروباتك كأدمن بصلاحيتي حذف وتثبيت الرسائل.\n"
    "3. من صفحة المجموعة اضغط «إضافة قسم»، اختر القروب، واكتب اسم القسم.\n"
    "4. داخل أي قسم اكتب الأوامر:\n\n"
    "<code>/alert نص الأمر</code>\nيقفل باقي أقسام المجموعة بالمدة الافتراضية.\n\n"
    "<code>/alert 10 نص الأمر</code>\nقفل 10 دقايق، والصفر يعني لين /unlock.\n\n"
    "<code>/alert 10 -سوالف نص الأمر</code>\nيقفل الكل ما عدا قسم سوالف.\n\n"
    "<code>/alert 10 +انستقرام +تيك نص الأمر</code>\nيقفل الانستقرام والتيك بس.\n\n"
    "<code>/unlock</code> يفك القفل.\n"
    "<code>/status</code> يعرض مين ضغط «تم».\n\n"
    "المجموعات مستقلة عن بعض، والقفل يشتغل بين أقسام المجموعة الواحدة فقط. "
    "الأوامر تشتغل لأدمنز القروب."
)


def picker_kb():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("اختيار قروب", request_chat=KeyboardButtonRequestChat(
                request_id=1, chat_is_channel=False, bot_is_member=True))],
            [KeyboardButton("إلغاء")],
        ],
        resize_keyboard=True, one_time_keyboard=True,
    )


async def show(update: Update, text: str, kb=None):
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML,
                                      disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await update.effective_chat.send_message(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def menu_view(uid):
    sets = user_sets(uid)
    rows = [[Btn(f"{s['name']} ({len(set_groups(s['id']))} قسم)", callback_data=f"set:{s['id']}")]
            for s in sets]
    rows.append([Btn("إنشاء مجموعة جديدة", callback_data="newset")])
    rows.append([Btn("طريقة الاستخدام", callback_data="help")])
    text = ("<b>مجموعات القروبات</b>\n"
            "كل مجموعة مستقلة عن الثانية، والقفل يشتغل بين أقسام المجموعة الواحدة بس.")
    if not sets:
        text += "\n\nما عندك مجموعات للحين، أنشئ أول مجموعة."
    return text, Kb(rows)


def set_view(sid):
    s = get_set(sid)
    gs = set_groups(sid)
    lines = "\n".join(
        f"- {esc(g['name'])}" + (" (مستثنى من القفل)" if g["exempt"] else "") for g in gs
    ) or "ما فيه أقسام للحين."
    mins = f"{s['default_minutes']} دقيقة" if s["default_minutes"] else "بدون مدة (يدوي)"
    state = "مقفلة حالياً" if set_locks(sid) else "مفتوحة"
    text = (f"<b>{esc(s['name'])}</b>\n\nالأقسام:\n{lines}\n\n"
            f"المدة الافتراضية: {mins}\nالحالة: {state}")
    rows, pair = [], []
    for g in gs:
        pair.append(Btn(g["name"], callback_data=f"grp:{g['chat_id']}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([Btn("إضافة قسم", callback_data=f"addgrp:{sid}")])
    rows.append([Btn("المدة الافتراضية", callback_data=f"mins:{sid}"),
                 Btn("تغيير الاسم", callback_data=f"renset:{sid}")])
    rows.append([Btn("حذف المجموعة", callback_data=f"delset:{sid}"),
                 Btn("رجوع", callback_data="menu")])
    return text, Kb(rows)


def group_view(cid):
    g = get_group(cid)
    ex = "نعم" if g["exempt"] else "لا"
    text = (f"<b>{esc(g['name'])}</b>\nالقروب: {esc(g['title'] or '')}\n"
            f"مستثنى من القفل: {ex}")
    rows = [
        [Btn("تغيير الاسم", callback_data=f"rengrp:{cid}"),
         Btn("تبديل الاستثناء", callback_data=f"exempt:{cid}")],
        [Btn("إزالة القسم", callback_data=f"rmgrp:{cid}"),
         Btn("رجوع", callback_data=f"set:{g['set_id']}")],
    ]
    return text, Kb(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not allowed(uid):
        await update.effective_message.reply_text("هذا البوت خاص.")
        return
    context.user_data.clear()
    text, kb = menu_view(uid)
    await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not allowed(uid):
        return
    parts = q.data.split(":")
    act = parts[0]
    ud = context.user_data

    if act == "menu":
        ud.clear()
        await show(update, *menu_view(uid))
        return
    if act == "help":
        await show(update, HELP, Kb([[Btn("رجوع", callback_data="menu")]]))
        return
    if act == "newset":
        ud["await"] = ("newset",)
        await show(update, "اكتب اسم المجموعة الجديدة:", Kb([[Btn("إلغاء", callback_data="menu")]]))
        return
    if act == "usetitle":
        st = ud.get("await")
        if st and st[0] == "grpname":
            await finalize_group(update, context, st[1], st[2], st[3], st[3])
        return

    # كل ما بعد هنا يحتاج رقم
    try:
        n = int(parts[1])
    except (IndexError, ValueError):
        return

    if act in ("set", "addgrp", "mins", "setmins", "renset", "delset", "delsetok"):
        s = owned(n, uid)
        if not s:
            await show(update, "ما لقيت المجموعة.", Kb([[Btn("رجوع", callback_data="menu")]]))
            return
        if act == "set":
            ud.clear()
            await show(update, *set_view(n))
        elif act == "addgrp":
            ud.clear()
            ud["add_to_set"] = n
            await update.effective_chat.send_message(
                "اضغط «اختيار قروب» تحت واختر القروب اللي تبي تضيفه.\n"
                "لازم يكون البوت أدمن فيه، وأنت أدمن فيه.",
                reply_markup=picker_kb(),
            )
        elif act == "mins":
            rows = [[Btn(f"{m} دقيقة", callback_data=f"setmins:{n}:{m}") for m in MINUTE_OPTIONS[:3]],
                    [Btn(f"{m} دقيقة", callback_data=f"setmins:{n}:{m}") for m in MINUTE_OPTIONS[3:]],
                    [Btn("بدون مدة (يدوي)", callback_data=f"setmins:{n}:0")],
                    [Btn("رجوع", callback_data=f"set:{n}")]]
            await show(update, "اختر المدة الافتراضية للقفل:", Kb(rows))
        elif act == "setmins":
            try:
                m = int(parts[2])
            except (IndexError, ValueError):
                return
            run("UPDATE sets SET default_minutes=? WHERE id=?", m, n)
            await show(update, *set_view(n))
        elif act == "renset":
            ud["await"] = ("renset", n)
            await show(update, "اكتب الاسم الجديد للمجموعة:", Kb([[Btn("إلغاء", callback_data=f"set:{n}")]]))
        elif act == "delset":
            await show(update, f"متأكد تبي تحذف مجموعة «{esc(s['name'])}»؟ ما راح ينحذف شي من القروبات نفسها.",
                       Kb([[Btn("نعم، احذف", callback_data=f"delsetok:{n}"),
                            Btn("إلغاء", callback_data=f"set:{n}")]]))
        elif act == "delsetok":
            await release_set(context.bot, n)
            for g in set_groups(n):
                await detach_group(context.bot, g["chat_id"])
            run("DELETE FROM sets WHERE id=?", n)
            await show(update, *menu_view(uid))
        return

    if act in ("grp", "rengrp", "exempt", "rmgrp"):
        g = get_group(n)
        s = get_set(g["set_id"]) if g else None
        if not g or not s or s["owner_id"] != uid:
            await show(update, "ما لقيت القسم.", Kb([[Btn("رجوع", callback_data="menu")]]))
            return
        if act == "grp":
            ud.clear()
            await show(update, *group_view(n))
        elif act == "rengrp":
            ud["await"] = ("rengrp", n)
            await show(update, "اكتب الاسم الجديد للقسم:", Kb([[Btn("إلغاء", callback_data=f"grp:{n}")]]))
        elif act == "exempt":
            run("UPDATE groups SET exempt = 1 - exempt WHERE chat_id=?", n)
            await show(update, *group_view(n))
        elif act == "rmgrp":
            await detach_group(context.bot, n)
            await show(update, *set_view(s["id"]))


async def on_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    msg, uid, bot = update.effective_message, update.effective_user.id, context.bot
    ud = context.user_data
    sid = ud.get("add_to_set")
    if not sid or not owned(sid, uid):
        await msg.reply_text("افتح صفحة المجموعة واضغط «إضافة قسم» أول.", reply_markup=ReplyKeyboardRemove())
        return

    async def fail(text):
        await msg.reply_text(text, reply_markup=picker_kb())

    existing = get_group(chat_id)
    if existing:
        if existing["set_id"] == sid:
            await fail("هذا القروب مضاف في هالمجموعة من قبل. اختر قروب ثاني أو اضغط إلغاء.")
        else:
            await fail("هذا القروب مرتبط بمجموعة ثانية. شيله منها أول ثم أضفه هنا.")
        return
    try:
        chat = await bot.get_chat(chat_id)
    except Exception:
        await fail("ما قدرت أوصل للقروب. تأكد إن البوت عضو فيه.")
        return
    if chat.type != "supergroup":
        await fail("القروب لازم يكون Supergroup (مثلاً فعّل سجل الرسائل للأعضاء أو حوّله من إعدادات القروب).")
        return
    try:
        m = await bot.get_chat_member(chat_id, uid)
        bm = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        await fail("ما قدرت أتحقق من الصلاحيات. تأكد إن البوت أدمن في القروب.")
        return
    if m.status not in ("administrator", "creator"):
        await fail("لازم تكون أدمن في القروب عشان تضيفه.")
        return
    if bm.status != "administrator":
        await fail("البوت مو أدمن في القروب. ارفعه أدمن مع صلاحية حذف الرسائل وتثبيتها ثم اختر القروب مرة ثانية.")
        return
    if not getattr(bm, "can_delete_messages", False):
        await fail("البوت ما عنده صلاحية حذف الرسائل. عطه الصلاحية ثم اختر القروب مرة ثانية.")
        return

    warn = ""
    if not getattr(bm, "can_pin_messages", False):
        warn = "\nتنبيه: البوت ما عنده صلاحية تثبيت الرسائل، فما راح يثبت الإعلان."
    ud.pop("add_to_set", None)
    ud["await"] = ("grpname", sid, chat_id, chat.title or str(chat_id))
    await msg.reply_text(f"تم اختيار القروب: {chat.title}{warn}", reply_markup=ReplyKeyboardRemove())
    await msg.reply_text(
        "اكتب اسم القسم (مثل: انستقرام)، أو اضغط الزر لاستخدام اسم القروب.",
        reply_markup=Kb([[Btn("استخدم اسم القروب", callback_data="usetitle")],
                         [Btn("إلغاء", callback_data=f"set:{sid}")]]),
    )


async def finalize_group(update: Update, context, sid, chat_id, title, name):
    uid = update.effective_user.id
    name = name.strip()
    key = make_key(name)
    if not owned(sid, uid):
        return
    if not key or len(name) > 30:
        await update.effective_chat.send_message("الاسم لازم يكون من 1 إلى 30 حرف ولا يبدأ بـ + أو -. اكتب اسم ثاني:")
        return
    if any(make_key(g["name"]) == key for g in set_groups(sid)):
        await update.effective_chat.send_message("فيه قسم بنفس الاسم في هالمجموعة. اكتب اسم ثاني:")
        return
    if get_group(chat_id):
        context.user_data.clear()
        await update.effective_chat.send_message("هذا القروب انضاف قبل.")
        return
    run("INSERT INTO groups(chat_id,set_id,name,title,pos) VALUES(?,?,?,?,"
        "(SELECT COALESCE(MAX(pos),0)+1 FROM groups WHERE set_id=?))", chat_id, sid, name, title, sid)
    context.user_data.clear()
    await show(update, *set_view(sid))


async def private_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, uid = update.effective_message, update.effective_user.id
    if not allowed(uid):
        return
    ud = context.user_data
    if msg.chat_shared:
        await on_chat_shared(update, context, msg.chat_shared.chat_id)
        return
    text = (msg.text or "").strip()
    if text == "إلغاء":
        ud.clear()
        await msg.reply_text("تم الإلغاء.", reply_markup=ReplyKeyboardRemove())
        await show(update, *menu_view(uid))
        return
    st = ud.get("await")
    if not st or not text:
        await msg.reply_text("اكتب /start لفتح القائمة.")
        return

    if st[0] == "newset":
        if len(text) > 40:
            await msg.reply_text("الاسم طويل، خله أقل من 40 حرف:")
            return
        cur = run("INSERT INTO sets(owner_id,name) VALUES(?,?)", uid, text)
        ud.clear()
        await show(update, *set_view(cur.lastrowid))
    elif st[0] == "renset":
        if not owned(st[1], uid) or len(text) > 40:
            await msg.reply_text("ما قدرت أغيّر الاسم. جرّب اسم أقصر.")
            return
        run("UPDATE sets SET name=? WHERE id=?", text, st[1])
        ud.clear()
        await show(update, *set_view(st[1]))
    elif st[0] == "grpname":
        await finalize_group(update, context, st[1], st[2], st[3], text)
    elif st[0] == "rengrp":
        g = get_group(st[1])
        s = get_set(g["set_id"]) if g else None
        key = make_key(text)
        if not g or not s or s["owner_id"] != uid:
            ud.clear()
            return
        if not key or len(text) > 30:
            await msg.reply_text("الاسم لازم يكون من 1 إلى 30 حرف ولا يبدأ بـ + أو -. اكتب اسم ثاني:")
            return
        if any(make_key(x["name"]) == key and x["chat_id"] != g["chat_id"] for x in set_groups(s["id"])):
            await msg.reply_text("فيه قسم بنفس الاسم في هالمجموعة. اكتب اسم ثاني:")
            return
        run("UPDATE groups SET name=? WHERE chat_id=?", text.strip(), g["chat_id"])
        ud.clear()
        await show(update, *group_view(g["chat_id"]))


# ================================================================ التشغيل
async def post_init(app: Application):
    """استرجاع حالة القفل بعد إعادة تشغيل البوت."""
    for r in sel("SELECT chat_id, set_id FROM locks"):
        locked_chats[r["chat_id"]] = r["set_id"]
    now = time.time()
    for r in sel("SELECT set_id, MAX(alert_id) AS aid, MAX(until) AS until FROM locks GROUP BY set_id"):
        if r["until"] is not None:
            schedule(app.bot, r["set_id"], r["aid"], r["until"] - now)


def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CommandHandler(["start", "menu"], start, filters.ChatType.PRIVATE))
    for name, fn in (("alert", alert), ("unlock", unlock), ("status", status)):
        app.add_handler(CommandHandler(name, fn, filters.ChatType.GROUPS))
        app.add_handler(CommandHandler(name, group_only, filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(ack, pattern=r"^ack:"))
    app.add_handler(CallbackQueryHandler(cb))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, private_msg))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, guard), group=1)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
