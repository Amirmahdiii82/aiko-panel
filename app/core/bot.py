"""The owners' bot (the same Bale/Telegram bot that sends notifications), interactive.

* /start shows a keyboard: record a sale or an expense (step-by-step flows), today's sales, this month, low stock,
  competitor prices (all contributed by the modules), backup now, system status, and the backup channel.
* Only chats listed in Settings → notification bot may use it; anyone else only gets their chat id. Recording needs
  the chat to be bound to a panel owner, and owner rights are re-checked on every step (a demoted owner loses it).
* Backup channel without knowing its id: an owner forwards any message from the channel to the bot (or an owner adds
  the bot to a channel as admin); the bot checks it may post there, saves it and sends the first backup.

One long-polling loop (Telegram through the outbound proxy, Bale directly). Because the loop takes every update,
the settings page's "find" buttons read the chats the loop has seen instead of calling getUpdates themselves.
"""
import asyncio
import inspect
import logging

import httpx

from . import activity, backup, db, integrations
from .botkit import Flow, Reply, Report
from .modules import loaded as modules

log = logging.getLogger("aiko.bot")
SEEN_KEY = "bot_seen_chats"
STATE_KEY = "bot_state"          # chat id → {"flow": "erp:sale", "st": {...}} or {"asking_who": True, "pending": cmd}
USERS_KEY = "bot_users"          # chat id → panel owner id (who records sales from this chat)
CANCEL = ("❌ انصراف", "x")
ALLOWED_UPDATES = ["message", "channel_post", "my_chat_member", "callback_query"]

CORE_BUTTONS = {
    "backup": "💾 پشتیبان همین الان",
    "status": "🩺 وضعیت سیستم",
    "channel": "📣 کانال پشتیبان",
    "help": "❓ راهنما",
}
HUB_BUTTONS = {
    "hub:tg": "📣 کانال تلگرام",
    "hub:blog": "📝 مجله و بلاگ",
    "hub:reports": "📊 گزارش و بازار",
    "hub:system": "⚙️ سیستم و بکاپ",
}
BOT_MENU_COMMANDS = [
    {"command": "start", "description": "منوی اصلی و مرتب پنل آیکو"},
    {"command": "sale", "description": "ثبت فروش جدید"},
    {"command": "expense", "description": "ثبت هزینه جدید"},
    {"command": "today", "description": "گزارش فروش امروز"},
    {"command": "tg_new", "description": "تولید پست جدید کانال تلگرام"},
    {"command": "status", "description": "وضعیت سیستم و اتصال‌ها"},
]
HELP = (
    "سلام 👋 به دستیار مدیریتی آیکو خوش اومدی.\n\n"
    "همه‌چیز رو توی ۶ دکمه‌ی مرتب پایین دسته‌بندی کردیم:\n"
    "• «🛍 ثبت فروش» و «💸 ثبت هزینه» ← دسترسی سریع روزانه\n"
    "• «📣 کانال تلگرام» ← تولید پست خودکار و تبدیل ویدیوی خام گوشی\n"
    "• «📝 مجله و بلاگ» ← مقالات سئو، صف انتشار و آپلود عکس‌ها\n"
    "• «📊 گزارش و بازار» ← فروش امروز/ماه، موجودی کم و قیمت رقبا\n"
    "• «⚙️ سیستم و بکاپ» ← وضعیت سرویس‌ها و پشتیبان‌گیری\n\n"
    "💡 نکته سریع: هر وقت ویدیوی خام ۱۰ ثانیه‌ای با گوشی گرفتی، مستقیم همین‌جا بفرست تا کپشن کانالش آماده بشه."
)


# ---------------------------------------------------------------- what the bot has seen (for the "find" buttons)
def seen_chats() -> list[dict]:
    return db.core.get_setting(SEEN_KEY, []) or []


def _remember(chat: dict, text: str = "") -> None:
    if chat.get("id") is None:
        return
    name = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) \
        or chat.get("username") or ""
    item = {"id": str(chat["id"]), "name": name, "type": chat.get("type") or "", "text": (text or "")[:60]}
    with db.core.tx() as con:
        items = [c for c in (db.core.get_setting(SEEN_KEY, [], con) or []) if c["id"] != item["id"]]
        db.core.set_setting(SEEN_KEY, [item, *items][:30], con)


def chats_for(token: str, kind: str) -> list[dict] | None:
    """The chats the polling loop has seen, when it is the bot being asked about (else None = ask the API)."""
    s = activity.notify_settings()
    if (s.get("token") or "").strip() == token and (s.get("bot") or "bale") == kind:
        return seen_chats()
    return None


# ---------------------------------------------------------------- buttons and commands
def _entries() -> list[tuple[str, Flow | Report]]:
    return [(f"{mid}:{cmd}", e) for mid, mod in modules.items() for cmd, e in mod.bot.items()]


def _buttons() -> list[tuple[str, str]]:
    """(command, label) for every keyboard button: module flows (record a sale, ...), module reports, then core."""
    entries = _entries()
    flows = [(c, e.label) for c, e in entries if isinstance(e, Flow)]
    reports = [(c, e.label) for c, e in entries if isinstance(e, Report)]
    return flows + reports + list(CORE_BUTTONS.items())


def _entry(cmd: str) -> Flow | Report | None:
    mid, _, name = (cmd or "").partition(":")
    mod = modules.get(mid)
    return mod.bot.get(name) if mod else None


def keyboard() -> dict:
    """Compact 3-row (6-button) hub keyboard so the chat stays clean and clutter-free."""
    rows: list[list[dict]] = []
    if _entry("erp:sale") or _entry("erp:expense"):
        row1 = []
        if _entry("erp:sale"):
            row1.append({"text": _entry("erp:sale").label})
        if _entry("erp:expense"):
            row1.append({"text": _entry("erp:expense").label})
        if row1:
            rows.append(row1)
    if "content" in modules:
        rows.append([
            {"text": HUB_BUTTONS["hub:tg"]},
            {"text": HUB_BUTTONS["hub:blog"]},
        ])
    rows.append([
        {"text": HUB_BUTTONS["hub:reports"]},
        {"text": HUB_BUTTONS["hub:system"]},
    ])
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}


def _hub_menu(hub_id: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Build clean inline sub-menu (title + buttons) for one of the 4 main hubs."""
    if hub_id == "hub:tg":
        rows = [
            [("✨ تولید پست جدید کانال (هوشمند / انتخاب فرمت)", "run:content:tg_new")],
            [("🎬 تبدیل ویدیوی خام گوشی به پست کانال", "run:content:tg_video")],
        ]
        return (
            "📣 مدیریت کانال تلگرام @Aiko_Cosmetics\n\n"
            "• اتوپایلوت کانال به‌صورت خودکار روزانه ۲ تا ۳ پست متنوع می‌سازد و با مهلت ۴۵ دقیقه‌ای برایت می‌فرستد.\n"
            "• برای ساخت دستی یا ارسال ویدیوی خام سواچ، یکی از گزینه‌های زیر را بزن (یا مستقیم ویدیو را همین‌جا بفرست):",
            rows,
        )
    if hub_id == "hub:blog":
        rows = [
            [("✨ تولید مقاله جدید", "run:content:blog_new"), ("📋 صف مقالات", "run:content:blog_queue")],
            [("🖼 پرامپت و عکس‌های مقاله", "run:content:blog_images"), ("✏️ ثبت اصلاحیه", "run:content:revise")],
        ]
        return ("📝 مدیریت مجله و مقالات سئو آیکو\n\nکدام بخش را باز کنم؟", rows)
    if hub_id == "hub:reports":
        rows: list[list[tuple[str, str]]] = []
        r1 = []
        if _entry("erp:today"):
            r1.append(("📊 فروش امروز", "run:erp:today"))
        if _entry("erp:month"):
            r1.append(("📈 گزارش این ماه", "run:erp:month"))
        if r1:
            rows.append(r1)
        r2 = []
        if _entry("erp:low"):
            r2.append(("⚠️ موجودی کم", "run:erp:low"))
        if _entry("pricing:prices"):
            r2.append(("🏷 قیمت رقبا", "run:pricing:prices"))
        if r2:
            rows.append(r2)
        return ("📊 گزارش‌های فروشگاه و بازار رقبا\n\nکدام گزارش را همین الان بگیرم؟", rows)
    rows = [
        [("🩺 وضعیت سیستم", "run:status"), ("💾 بکاپ همین الان", "run:backup")],
        [("📣 تنظیم کانال پشتیبان", "run:channel"), ("❓ راهنمای سریع", "run:help")],
    ]
    return ("⚙️ تنظیمات سیستم و پشتیبان‌گیری\n\nیکی از گزینه‌های زیر را انتخاب کن:", rows)


def _command_for(text: str) -> str | None:
    text = (text or "").strip()
    if text in HUB_BUTTONS.values():
        return next(k for k, v in HUB_BUTTONS.items() if v == text)
    if text.startswith("/"):
        word = text[1:].split()[0].split("@")[0].lower() if len(text) > 1 else ""
        aliases = {"start": "help", "menu": "help", "help": "help", "backup": "backup", "status": "status",
                   "channel": "channel"}
        if word in aliases:
            return aliases[word]
        return next((c for c, _ in _buttons() if c.split(":")[-1] == word), None)
    return next((c for c, label in _buttons() if label == text), None)


def _status_text() -> str:
    from .router import setup_status
    s = setup_status(user=None)
    mark = lambda ok: "✅" if ok else "⚪️"  # noqa: E731
    t = s["backup"]
    if not t["chat_id"]:
        channel = "کانال تنظیم نشده"
    elif t["last_at"]:
        channel = f"هر {t['hours']} ساعت، آخرین ارسال {t['last_at'][:16].replace('T', ' ')}"
    else:
        channel = "هنوز ارسال نشده"
    lines = ["🩺 وضعیت پنل آیکو",
             f"{mark(s['woo']['ok'])} سایت: {s['woo']['url'] if s['woo']['ok'] else 'وصل نیست'}",
             f"{mark(s['proxy']['ok'])} پروکسی خروجی: {'فعال' if s['proxy']['ok'] else 'تنظیم نشده'}",
             f"{mark(s['bot']['ok'])} ربات اعلان‌ها",
             f"{mark(t['ok'])} پشتیبان در کانال: {channel}",
             f"{mark(s['openrouter']['ok'])} OpenRouter (استودیو)"]
    if t["last_ok"] is False:
        lines.append(f"⚠️ خطای آخرین پشتیبان: {t['last_error']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- talking to the bot API
class _Api:
    def __init__(self, client: httpx.AsyncClient, base: str):
        self.client, self.base = client, base

    async def call(self, method: str, **params) -> dict:
        r = await self.client.post(self.base + method, json=params)
        try:
            return r.json()
        except ValueError:
            return {"ok": False, "description": f"HTTP {r.status_code}"}

    async def send(self, chat_id, text: str, **extra) -> dict:
        return await self.call("sendMessage", chat_id=chat_id, text=text[:4000], **extra)

    async def download_file(self, file_id: str) -> bytes | None:
        meta = await self.call("getFile", file_id=file_id)
        file_path = ((meta.get("result") or {}).get("file_path") or "").lstrip("/")
        if not meta.get("ok") or not file_path:
            return None
        root, sep, rest = self.base.rpartition("/bot")
        if not sep:
            return None
        r = await self.client.get(f"{root}/file/bot{rest}{file_path}")
        return r.content if r.status_code == 200 and r.content else None


# ---------------------------------------------------------------- who may do what
def _allowed(chat_id) -> bool:
    ids = {c.strip() for c in str(activity.notify_settings().get("chat_ids") or "").replace("،", ",").split(",") if c.strip()}
    return str(chat_id) in ids


def _owners() -> list[dict]:
    with db.core.read() as con:
        return db.rows(con.execute("SELECT id, name FROM users WHERE is_admin = 1 AND active = 1 ORDER BY id"))


def _panel_user(chat_id) -> dict | None:
    """The owner bound to this chat — only while they are still an active owner (fails closed)."""
    uid = (db.core.get_setting(USERS_KEY, {}) or {}).get(str(chat_id))
    return next((o for o in _owners() if o["id"] == uid), None) if uid else None


# ---------------------------------------------------------------- flow state
def _state(chat_id) -> dict | None:
    return (db.core.get_setting(STATE_KEY, {}) or {}).get(str(chat_id))


def _save_state(chat_id, value: dict | None) -> None:
    with db.core.tx() as con:
        states = db.core.get_setting(STATE_KEY, {}, con) or {}
        if value is None:
            states.pop(str(chat_id), None)
        else:
            states[str(chat_id)] = value
        db.core.set_setting(STATE_KEY, states, con)


def _user_message(cmd: str, exc: Exception) -> str | None:
    """The error text when it is one the flow's module declared as user-facing (shown as-is), else None."""
    mod = modules.get(cmd.partition(":")[0])
    handled = tuple(mod.exception_handlers) if mod else ()
    return str(exc) if handled and isinstance(exc, handled) else None


async def _send_reply(api: _Api, chat_id, reply: Reply) -> None:
    if reply.done:
        if reply.buttons:
            rows = [[{"text": label, "callback_data": data} for label, data in row] for row in reply.buttons]
            await api.send(chat_id, reply.text, reply_markup={"inline_keyboard": rows})
        else:
            await api.send(chat_id, reply.text, reply_markup=keyboard())
        return
    rows = [[{"text": label, "callback_data": data} for label, data in row] for row in reply.buttons]
    rows.append([{"text": CANCEL[0], "callback_data": CANCEL[1]}])
    await api.send(chat_id, reply.text, reply_markup={"inline_keyboard": rows})


async def _ask_who(api: _Api, chat_id, pending: str | None = None) -> None:
    owners = _owners()
    if not owners:
        _save_state(chat_id, None)
        await api.send(chat_id, "هیچ مدیر فعالی در پنل نیست؛ اول در پنل یک مدیر کل فعال کنید.", reply_markup=keyboard())
        return
    state = _state(chat_id) or {}
    state.update(asking_who=True, **({"pending": pending} if pending else {}))
    _save_state(chat_id, state)
    await api.send(chat_id, "یک بار بگویید شما کدام مدیر پنل هستید (فروش‌ها و هزینه‌ها به نام شما ثبت می‌شوند):",
                   reply_markup={"inline_keyboard": [[{"text": o["name"], "callback_data": f"who:{o['id']}"}] for o in owners]
                                 + [[{"text": CANCEL[0], "callback_data": CANCEL[1]}]]})


async def _start_flow(api: _Api, chat_id, cmd: str, user: dict) -> None:
    flow = _entry(cmd)
    if not isinstance(flow, Flow):
        _save_state(chat_id, None)
        await api.send(chat_id, "این بخش در دسترس نیست.", reply_markup=keyboard())
        return
    st: dict = {}
    try:
        reply = await asyncio.to_thread(flow.start, user, st)
    except Exception as exc:
        log.exception("bot flow %s failed to start", cmd)
        _save_state(chat_id, None)
        await api.send(chat_id, f"❌ {_user_message(cmd, exc) or 'شروع نشد؛ دوباره امتحان کنید.'}", reply_markup=keyboard())
        return
    _save_state(chat_id, None if reply.done else {"flow": cmd, "st": st})
    await _send_reply(api, chat_id, reply)


async def _continue_flow(api: _Api, chat_id, state: dict, *, text=None, data=None, file_bytes=None, file_name=None,
                         video_file_id=None) -> None:
    flow = _entry(state["flow"])
    if not isinstance(flow, Flow):
        _save_state(chat_id, None)
        return
    user = _panel_user(chat_id)
    if not user:                         # no longer an owner, or deactivated: ask again, keep what was entered
        await _ask_who(api, chat_id)
        return
    st = state["st"]
    snapshot = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) for k, v in st.items()}
    try:
        kwargs: dict = {"text": text, "data": data}
        params = inspect.signature(flow.handle).parameters
        if "file_bytes" in params:
            kwargs["file_bytes"] = file_bytes
        if "file_name" in params:
            kwargs["file_name"] = file_name
        if "video_file_id" in params:
            kwargs["video_file_id"] = video_file_id
        if "chat_id" in params:
            kwargs["chat_id"] = chat_id
        reply = await asyncio.to_thread(flow.handle, user, st, **kwargs)
    except Exception as exc:
        # keep everything entered so far (e.g. a 4-item cart): the owner fixes this step or cancels
        _save_state(chat_id, {"flow": state["flow"], "st": snapshot})
        message = _user_message(state["flow"], exc)
        if message is None:
            log.exception("bot flow %s failed", state["flow"])
        await api.send(chat_id, f"❌ {message or 'خطایی پیش آمد'}.\nچیزی ثبت نشد؛ همین مرحله را دوباره انجام دهید یا «انصراف».",
                       reply_markup={"inline_keyboard": [[{"text": CANCEL[0], "callback_data": CANCEL[1]}]]})
        return
    _save_state(chat_id, None if reply.done else {"flow": state["flow"], "st": st})
    await _send_reply(api, chat_id, reply)


# ---------------------------------------------------------------- commands and backup channel
async def _set_channel(api: _Api, chat: dict, bot_id: int, reply_to=None) -> None:
    """Make `chat` the backup channel if the bot may post there, then send the first backup."""
    title = chat.get("title") or str(chat.get("id"))
    via = backup.channel_settings()["via"]
    if via != (activity.notify_settings().get("bot") or "bale"):        # backups go to the other messenger
        if reply_to:
            await api.send(reply_to, f"پشتیبان‌ها به کانالی در {backup.MESSENGERS[via]} فرستاده می‌شوند، نه اینجا. "
                                     "کانال را در پنل: تنظیمات ← پشتیبان تنظیم کنید.")
        return
    member = await api.call("getChatMember", chat_id=chat["id"], user_id=bot_id)
    res = member.get("result") or {}
    can_post = res.get("status") == "creator" or (res.get("status") == "administrator" and res.get("can_post_messages", True))
    if not can_post:
        if reply_to:
            await api.send(reply_to, f"⛔️ در کانال «{title}» اجازه ارسال پیام ندارم.\n"
                                     "کانال ← Administrators ← این ربات ← «Post Messages» را روشن کنید و دوباره پیامی فوروارد کنید.")
        return
    backup._save_channel({"chat_id": str(chat["id"]), "enabled": True})
    activity.record(None, "core", "backup", f"کانال پشتیبان تنظیم شد: {title}", "از طریق ربات")
    await api.send(chat["id"], "✅ این کانال برای پشتیبان خودکار پنل آیکو تنظیم شد. هر ساعت یک فایل از همه داده‌ها اینجا می‌آید.")
    result = await backup.send_to_channel(manual=True)
    if reply_to:
        await api.send(reply_to, f"✅ کانال «{title}» برای پشتیبان تنظیم شد و "
                                 + ("اولین پشتیبان فرستاده شد. از این به بعد هر ساعت خودکار." if result["ok"]
                                    else f"ولی ارسال اولین پشتیبان ناموفق بود: {result['error']}"))


async def _run_command(api: _Api, chat_id, cmd: str) -> None:
    if cmd in HUB_BUTTONS:
        title, btn_rows = _hub_menu(cmd)
        inline = [[{"text": lbl, "callback_data": cb} for lbl, cb in row] for row in btn_rows]
        await api.send(chat_id, title, reply_markup={"inline_keyboard": inline})
    elif cmd == "help":
        await api.send(chat_id, HELP, reply_markup=keyboard())
    elif cmd == "status":
        await api.send(chat_id, await asyncio.to_thread(_status_text), reply_markup=keyboard())
    elif cmd == "backup":
        if not backup.channel_settings()["chat_id"]:
            await api.send(chat_id, "کانال پشتیبان هنوز تنظیم نشده. «📣 کانال پشتیبان» را بزنید.")
            return
        await api.send(chat_id, "⏳ در حال گرفتن پشتیبان…")
        r = await backup.send_to_channel(manual=True)
        await api.send(chat_id, f"✅ پشتیبان ({r['size'] / 1048576:.2f} MB) در کانال فرستاده شد." if r["ok"]
                       else f"❌ ناموفق: {r['error']}")
    elif cmd == "channel":
        t = backup.channel_settings()
        now = f"کانال فعلی: {t['chat_id']}\n\n" if t["chat_id"] else ""
        await api.send(chat_id, now + "۱) مرا در کانال پشتیبان «مدیر» کنید (اجازه Post Messages).\n"
                                      "۲) یک پیام از همان کانال را برای من فوروارد کنید.\n"
                                      "خودم کانال را پیدا و تنظیم می‌کنم و اولین پشتیبان را می‌فرستم.")
    else:
        entry = _entry(cmd)
        if isinstance(entry, Flow):
            user = _panel_user(chat_id)
            if user:
                await _start_flow(api, chat_id, cmd, user)
            else:
                await _ask_who(api, chat_id, pending=cmd)
        elif isinstance(entry, Report):
            try:
                text = await asyncio.to_thread(entry.fn)
            except Exception:
                log.exception("bot report %s failed", cmd)
                text = "❌ گزارش آماده نشد؛ دوباره امتحان کنید."
            await api.send(chat_id, text, reply_markup=keyboard())


# ---------------------------------------------------------------- updates
async def _callback(api: _Api, cq: dict) -> None:
    """An inline button was tapped."""
    await api.call("answerCallbackQuery", callback_query_id=cq["id"])
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    data = cq.get("data") or ""
    if chat_id is None or not _allowed(chat_id):
        return
    state = _state(chat_id)
    if data == CANCEL[1]:
        _save_state(chat_id, None)
        await api.send(chat_id, "لغو شد؛ چیزی ثبت نشد.", reply_markup=keyboard())
        return
    if data.startswith("who:"):
        if not (state or {}).get("asking_who"):
            return                           # an old "who are you" button: never rebind silently
        uid = int(data[4:]) if data[4:].isdigit() else 0
        if uid not in {o["id"] for o in _owners()}:
            return
        with db.core.tx() as con:
            users = db.core.get_setting(USERS_KEY, {}, con) or {}
            users[str(chat_id)] = uid
            db.core.set_setting(USERS_KEY, users, con)
        user = _panel_user(chat_id)
        state.pop("asking_who", None)
        pending = state.pop("pending", None)
        _save_state(chat_id, state if state.get("flow") else None)
        await api.send(chat_id, f"✅ شما «{user['name']}» هستید."
                       + ("\nادامه دهید؛ چیزهایی که وارد کرده بودید سر جایش است." if state.get("flow") else ""),
                       reply_markup=keyboard())
        if pending:
            await _start_flow(api, chat_id, pending, user)
        return
    if data.startswith("run:"):
        _save_state(chat_id, None)
        await _run_command(api, chat_id, data[4:])
        return
    prefix = data.partition(":")[0]
    mod = modules.get(prefix) if ":" in data else None
    if mod and mod.bot_callback:
        # Out-of-flow module inline buttons (e.g. content:approve:42) work even if another flow was open.
        _save_state(chat_id, None)
        user = _panel_user(chat_id)
        if not user:
            await _ask_who(api, chat_id)
            return
        try:
            cb_params = inspect.signature(mod.bot_callback).parameters
            res = mod.bot_callback(user, data, chat_id=chat_id) if "chat_id" in cb_params else mod.bot_callback(user, data)
            if asyncio.iscoroutine(res):
                res = await res
        except Exception as exc:
            log.exception("bot callback %s failed", data)
            msg = _user_message(data, exc) or "خطایی پیش آمد؛ دوباره امتحان کنید."
            await api.send(chat_id, f"❌ {msg}", reply_markup=keyboard())
            return
        if isinstance(res, tuple) and len(res) == 4 and res[0] == "flow":
            _, flow_cmd, flow_st, reply = res
            _save_state(chat_id, None if reply.done else {"flow": flow_cmd, "st": flow_st})
            await _send_reply(api, chat_id, reply)
        elif isinstance(res, Reply):
            await _send_reply(api, chat_id, res)
        return
    if not state or not state.get("flow"):
        await api.send(chat_id, "این دکمه قدیمی است؛ از دکمه‌های پایین دوباره شروع کنید.", reply_markup=keyboard())
        return
    await _continue_flow(api, chat_id, state, data=data)


async def handle(api: _Api, upd: dict, bot_id: int) -> None:
    if "callback_query" in upd:
        await _callback(api, upd["callback_query"])
        return
    if "my_chat_member" in upd:
        m = upd["my_chat_member"]
        chat = m.get("chat") or {}
        _remember(chat)
        new = (m.get("new_chat_member") or {}).get("status")
        # an OWNER made the bot admin of a channel and none is set yet: that is the backup channel.
        # (Anyone can add a bot to their own channel; backups must never follow a stranger.)
        if (chat.get("type") == "channel" and new == "administrator" and _allowed((m.get("from") or {}).get("id"))
                and not backup.channel_settings()["chat_id"]):
            await _set_channel(api, chat, bot_id)
        return
    if "channel_post" in upd:
        _remember(upd["channel_post"].get("chat") or {}, upd["channel_post"].get("text") or "")
        return
    msg = upd.get("message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    _remember(chat, msg.get("text") or "")
    if chat.get("type") != "private":
        return
    if not _allowed(chat["id"]):
        await api.send(chat["id"], f"این ربات فقط برای مدیران پنل آیکو است.\nشناسه شما: {chat['id']}\n"
                                   "اگر مدیر هستید، این شناسه را در پنل ← تنظیمات ← ربات اعلان‌ها اضافه کنید.")
        return
    # a message forwarded from a channel: use that channel for backups
    origin = msg.get("forward_origin") or {}
    fchat = origin.get("chat") if origin.get("type") == "channel" else msg.get("forward_from_chat")
    if fchat and fchat.get("type") == "channel":
        _remember(fchat)
        await _set_channel(api, fchat, bot_id, reply_to=chat["id"])
        return
    text = msg.get("text") or msg.get("caption") or ""
    photo_id, file_name, video_id = None, "", None
    if msg.get("video"):
        video_id = msg["video"].get("file_id")
    elif msg.get("video_note"):
        video_id = msg["video_note"].get("file_id")
    elif isinstance(msg.get("document"), dict) and str(msg["document"].get("mime_type") or "").startswith("video/"):
        video_id = msg["document"].get("file_id")
    elif msg.get("photo"):
        photo_id = msg["photo"][-1].get("file_id")
        file_name = "telegram-photo.jpg"
    elif isinstance(msg.get("document"), dict) and str(msg["document"].get("mime_type") or "").startswith("image/"):
        photo_id = msg["document"].get("file_id")
        file_name = msg["document"].get("file_name") or "telegram-image.webp"

    cmd = _command_for(text)
    state = _state(chat["id"])
    if cmd:
        if state:
            _save_state(chat["id"], None)        # a main button in the middle of a flow: start over with that
        await _run_command(api, chat["id"], cmd)
    elif state and state.get("flow"):
        file_bytes = None
        if photo_id:
            await api.send(chat["id"], "⏳ در حال دریافت، بهینه‌سازی WebP و جاگذاری عکس در وردپرس…")
            file_bytes = await api.download_file(photo_id)
            if not file_bytes:
                await api.send(chat["id"], "❌ دریافت فایل عکس از تلگرام ناموفق بود؛ دوباره بفرستید.")
                return
        await _continue_flow(api, chat["id"], state, text=text, file_bytes=file_bytes, file_name=file_name,
                             video_file_id=video_id)
    elif video_id and _entry("content:tg_video"):
        user = _panel_user(chat["id"])
        if not user:
            await _ask_who(api, chat["id"], pending="content:tg_video")
        else:
            st_init = {"flow": "content:tg_video", "st": {}}
            _save_state(chat["id"], st_init)
            await _continue_flow(api, chat["id"], st_init, text=text, video_file_id=video_id)
    elif photo_id and _entry("content:blog_images"):
        await _run_command(api, chat["id"], "content:blog_images")
    else:
        await api.send(chat["id"], "یکی از دکمه‌های پایین را بزنید 👇", reply_markup=keyboard())


async def loop() -> None:
    """Long-poll the notification bot forever (restarted by jobs.supervise if it ever crashes)."""
    bot_id, token_seen = None, None
    while True:
        s = activity.notify_settings()
        token, kind = (s.get("token") or "").strip(), s.get("bot") or "bale"
        base = activity.bot_base(kind)
        if not token or not base:
            await asyncio.sleep(30)
            continue
        if token != token_seen:
            bot_id, token_seen = None, token
        try:
            async with activity.bot_client(kind, timeout=45) as client:
                api = _Api(client, base.format(token=token))
                if bot_id is None:
                    me = await api.call("getMe")
                    if not me.get("ok"):
                        log.warning("bot token rejected: %s", me.get("description"))
                        await asyncio.sleep(120)
                        continue
                    bot_id = me["result"]["id"]
                    if kind == "telegram":
                        await api.call("setMyCommands", commands=BOT_MENU_COMMANDS)
                offset = db.core.get_setting("bot_offset", 0) or 0
                # 25 s: a connection left idle longer across the border tends to be cut
                r = await api.call("getUpdates", offset=offset, timeout=25, allowed_updates=ALLOWED_UPDATES)
                updates = (r.get("result") or []) if r.get("ok") else []
                if not r.get("ok"):
                    log.warning("getUpdates failed: %s", r.get("description"))
                    await asyncio.sleep(15)
                for upd in updates:
                    db.core.set_setting("bot_offset", upd["update_id"] + 1)
                    try:
                        await handle(api, upd, bot_id)
                    except Exception:
                        log.exception("bot update failed")
                if not updates and kind == "bale":
                    await asyncio.sleep(2)          # in case the server ignores long polling
        except (httpx.HTTPError, ValueError) as exc:
            log.info("bot poll: %s (proxy=%s)", exc.__class__.__name__, bool(integrations.proxy_url()))
            await asyncio.sleep(15)
