"""Telegram human-approval cards, AI image slot prompt/upload flow, and bot commands for blog content."""
import asyncio
import logging

from ...core import activity, botkit
from ...core.botkit import Flow, Reply, Report
from . import bridge, db, media_slots

log = logging.getLogger("aiko.content.approval")
STATUS_FA = {
    "pending_topic": "💡 پیشنهاد موضوع",
    "producing": "⚙️ در حال نگارش",
    "pending_approval": "⏳ منتظر تأیید",
    "revision_requested": "✏️ در حال اصلاح",
    "published": "✅ منتشر شده",
    "rejected": "🗑 رد شده",
    "failed": "❌ خطا",
}


def _slot_counts(article: dict) -> tuple[int, int]:
    slots = media_slots.normalize_slots(
        article.get("images"),
        title=article.get("title") or "",
        slug=article.get("slug") or "",
        focus_keyword=article.get("focus_keyword") or "",
    )
    done = sum(1 for s in slots if s.get("uploaded"))
    return done, len(slots)


def format_review_message(article: dict) -> str:
    """Build a crisp Persian review card safely under Telegram's 4096-char limit."""
    qc_map = {"PASS": "✅ قبول", "PASS_WITH_WARNINGS": "⚠️ قبول با هشدار", "FAIL": "❌ رد در کنترل کیفیت"}
    qc_label = qc_map.get(article.get("qc_status") or "", "بررسی‌شده")
    products = article.get("products") or []
    sources = article.get("sources") or []
    warnings = (article.get("qc_report") or {}).get("warnings") or []
    done_imgs, total_imgs = _slot_counts(article)

    lines = [
        f"📝 پیش‌نویس مقاله آماده بررسی است (#{article['id']})",
        f"📌 عنوان (H1): {article['title']}",
    ]
    if article.get("seo_title"):
        lines.append(f"🔎 SEO Title: {article['seo_title']}")
    if article.get("meta_description"):
        lines.append(f"🧾 Meta: {article['meta_description'][:220]}")
    if article.get("slug"):
        lines.append(f"🔗 Slug: /{article['slug']}/")
    if article.get("focus_keyword"):
        lines.append(f"🎯 کلمه کلیدی: {article['focus_keyword']}"
                     + (f" ({article['search_intent']})" if article.get("search_intent") else ""))
    if article.get("category"):
        lines.append(f"📂 دسته: {article['category']}")
    lines.append(f"🛍 محصولات آیکو: {len(products)} مورد | 🖼 عکس‌ها: {done_imgs} از {total_imgs} | 📚 منابع: {len(sources)}")
    if products:
        names = "، ".join(str(p.get("name") or p)[:50] for p in products[:4])
        lines.append(f"   • {names}")
    lines.append(f"🛡 کنترل کیفیت: {qc_label} | 💰 هزینه AI: ${article.get('cost_usd', 0):.4f}")
    if warnings:
        lines.append("⚠️ هشدارها: " + "؛ ".join(str(w)[:120] for w in warnings[:3]))
    if article.get("revision_count"):
        lines.append(f"🔄 نسخه اصلاح‌شده شماره {article['revision_count']}")
    if article.get("preview_url"):
        lines.append(f"\n👁 پیش‌نمایش مقاله در سایت:\n{article['preview_url']}")
    lines.append(
        f"\n💡 این مقاله {total_imgs} عکس نیاز دارد؛ روی «🖼 پرامپت‌ها و ارسال عکس» بزنید "
        "تا پرامپت Gemini/ChatGPT را کپی کنید و عکس‌ها را همین‌جا بفرستید."
    )
    return "\n".join(lines)[:3800]


def _approval_button_rows(article: dict) -> list[list[tuple[str, str]]]:
    done_imgs, total_imgs = _slot_counts(article)
    art_id = article["id"]
    rows: list[list[tuple[str, str]]] = [
        [(f"🖼 پرامپت‌ها و ارسال عکس ({done_imgs}/{total_imgs})", f"content:images:{art_id}")],
    ]
    if article.get("status") != "published":
        rows.append([("✅ تأیید و انتشار نهایی", f"content:approve:{art_id}")])
        rows.append([
            ("✏️ درخواست اصلاح متن", f"content:revise:{art_id}"),
            ("🗑 رد پیش‌نویس", f"content:reject:{art_id}"),
        ])
    if article.get("revision_count"):
        rows.append([("↩️ بازگردانی نسخه قبلی وردپرس", f"content:undo:{art_id}")])
    return rows


def approval_keyboard(article_id: int, *, done_imgs: int = 0, total_imgs: int = 3, has_revisions: bool = False) -> dict:
    rows = [
        [{"text": f"🖼 پرامپت‌ها و ارسال عکس ({done_imgs}/{total_imgs})", "callback_data": f"content:images:{article_id}"}],
        [{"text": "✅ تأیید و انتشار نهایی", "callback_data": f"content:approve:{article_id}"}],
        [
            {"text": "✏️ درخواست اصلاح متن", "callback_data": f"content:revise:{article_id}"},
            {"text": "🗑 رد پیش‌نویس", "callback_data": f"content:reject:{article_id}"},
        ],
    ]
    if has_revisions:
        rows.append([{"text": "↩️ بازگردانی نسخه قبلی وردپرس", "callback_data": f"content:undo:{article_id}"}])
    return {"inline_keyboard": rows}


def _format_slots_prompt_guide(article: dict, active_slot: str) -> tuple[str, list[list[tuple[str, str]]]]:
    slots = article.get("images") or []
    done = sum(1 for s in slots if s.get("uploaded"))
    lines = [
        f"🖼 راهنمای عکس‌های مقاله #{article['id']}: «{article['title'][:65]}»",
        f"📊 وضعیت: {done} از {len(slots)} عکس جاگذاری شده است.\n",
        "می‌توانید پرامپت انگلیسی هر عکس را به ChatGPT یا Gemini بدهید (یا عبارت Pinterest را سرچ کنید) "
        "و عکس نهایی را مستقیم در همین چت ارسال کنید:\n",
    ]
    slot_buttons: list[tuple[str, str]] = []
    for idx, s in enumerate(slots, 1):
        mark = "✅" if s.get("uploaded") else ("👉" if s["slot"] == active_slot else "⏳")
        short_label = "کاور ۱۶:۹" if s["slot"] == "cover" else f"عکس {idx - 1}"
        slot_buttons.append((f"{mark} {short_label}", f"slot:{s['slot']}"))
        lines.append(f"{mark} {idx}) {s['label_fa']} [{s.get('aspect_ratio') or '4:3'}]")
        lines.append(f"🤖 Prompt:\n{s['ai_prompt']}")
        if s.get("pinterest_query"):
            lines.append(f"📌 Pinterest: {s['pinterest_query']}")
        lines.append("")

    active_obj = next((s for s in slots if s["slot"] == active_slot), slots[0] if slots else None)
    if active_obj:
        lines.append(f"📤 الان هر عکسی بفرستید در جایگاه «{active_obj['label_fa']}» بهینه‌سازی (WebP) و در وردپرس ثبت می‌شود.")
        lines.append("(برای تغییر جایگاه، روی دکمه‌های زیر بزنید.)")

    rows: list[list[tuple[str, str]]] = []
    for i in range(0, len(slot_buttons), 3):
        rows.append(slot_buttons[i:i + 3])
    rows.append([("✔️ اتمام عکس‌ها و بازگشت", "done:1")])
    return "\n".join(lines)[:3850], rows


async def _broadcast_telegram(text: str, reply_markup: dict | None = None) -> tuple[bool, str]:
    settings = activity.notify_settings()
    token = (settings.get("token") or "").strip()
    chat_ids = [c.strip() for c in str(settings.get("chat_ids") or "").replace("،", ",").split(",") if c.strip()]
    kind = settings.get("bot") or "bale"
    base = activity.bot_base(kind)
    if not token or not chat_ids or not base:
        return False, "توکن ربات یا شناسه چت مدیران تنظیم نشده است."
    url = base.format(token=token) + "sendMessage"
    errors = []
    async with activity.bot_client(kind) as client:
        for cid in chat_ids:
            payload: dict = {"chat_id": cid, "text": text[:3900]}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            try:
                r = await client.post(url, json=payload)
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if r.status_code != 200 or not body.get("ok", False):
                    errors.append(f"{cid}: {body.get('description') or r.status_code}")
            except Exception as exc:
                errors.append(f"{cid}: {exc.__class__.__name__}")
    if errors:
        log.warning("telegram content broadcast failed: %s", errors)
        return False, "؛ ".join(errors)
    return True, "ارسال شد"


async def send_approval_card(article: dict) -> tuple[bool, str]:
    done_imgs, total_imgs = _slot_counts(article)
    kb = approval_keyboard(
        article["id"],
        done_imgs=done_imgs,
        total_imgs=total_imgs,
        has_revisions=bool(article.get("revision_count")),
    )
    return await _broadcast_telegram(format_review_message(article), kb)


async def send_topics_card(topics: list[dict]) -> tuple[bool, str]:
    if not topics:
        return False, "موضوعی ثبت نشد"
    lines = ["💡 موضوعات پیشنهادی جدید برای بلاگ آیکو:\n"]
    buttons = []
    for idx, t in enumerate(topics[:5], 1):
        lines.append(f"{idx}. {t['title']}")
        if t.get("focus_keyword"):
            lines.append(f"   🎯 کلیدواژه: {t['focus_keyword']} ({t.get('search_intent') or 'آموزشی'})")
        buttons.append([{"text": f"✍️ نگارش موضوع {idx}: {t['title'][:28]}", "callback_data": f"content:write:{t['id']}"}])
    lines.append("\nروی هر موضوع بزنید تا نگارش کامل و ساخت پیش‌نویس وردپرس شروع شود (در پنل هم قابل مشاهده است).")
    return await _broadcast_telegram("\n".join(lines), {"inline_keyboard": buttons})


async def start_production(article_id: int, *, user: dict) -> tuple[bool, str]:
    art = db.get_article(article_id)
    if not art:
        return False, "موضوع پیدا نشد."
    payload = {
        "pipeline_run_id": art["pipeline_run_id"],
        "title": art["title"],
        "slug": art["slug"],
        "focus_keyword": art["focus_keyword"] or art["title"],
        "secondary_keywords": art["secondary_keywords"],
        "search_intent": art["search_intent"] or "آموزشی / راهنمای انتخاب",
        "category": art["category"],
        "angle": art["feedback"],
        "requested_by": user.get("name") or user.get("username") or "admin",
    }
    ok, msg = await bridge.post_to_n8n(bridge.settings()["produce_webhook"], payload)
    if not ok:
        return False, f"ارسال به n8n ناموفق بود: {msg}"
    db.record_decision(article_id, "producing", user_id=user.get("id"))
    return True, "فرآیند تحقیق و نگارش مقاله در n8n شروع شد."


async def apply_decision(article_id: int, decision: str, *, user: dict, feedback: str = "",
                         from_worker_thread: bool = False) -> tuple[bool, str]:
    """Record the owner's decision and notify n8n's publishing/revision webhook."""
    article = db.get_article(article_id)
    if not article:
        return False, "مقاله پیدا نشد."
    if article["status"] == "published" and decision == "APPROVE":
        return False, "این مقاله قبلاً منتشر شده است."

    status_map = {"APPROVE": "published", "REQUEST_CHANGES": "revision_requested", "REJECT": "rejected"}
    recorded_status = status_map.get(decision)
    if not recorded_status:
        return False, "تصمیم نامعتبر است."

    payload = {
        "article_id": article["id"],
        "pipeline_run_id": article["pipeline_run_id"],
        "wp_post_id": article["wp_post_id"],
        "decision": decision,
        "feedback": feedback.strip(),
        "approved_by": user.get("name") or user.get("username") or str(user.get("id")),
    }
    ok, msg = await bridge.post_to_n8n(bridge.settings()["publish_webhook"], payload)
    if not ok:
        return False, f"ارسال تصمیم به n8n ناموفق بود: {msg}"

    db.record_decision(article_id, recorded_status, user_id=user.get("id"), feedback=feedback.strip())
    if not from_worker_thread:
        activity.record(None, "content", decision.lower(), f"تصمیم مقاله #{article_id}: {STATUS_FA[recorded_status]}",
                        article["title"], user_id=user.get("id"), notify=True)
    return True, "انجام شد"


async def handle_inline_callback(user: dict, data: str, *, chat_id=None):
    """Handle `content:<write|approve|revise|reject|images|undo|tgpub|tgedit|tgcancel>:<id>` from core/bot.py."""
    parts = data.split(":", 2)
    if len(parts) != 3:
        return Reply("دکمه نامعتبر است.", done=True)
    action, raw_id = parts[1], parts[2].strip()

    if action in ("tgpub", "tgcancel", "tgedit", "tgreel"):
        if not raw_id:
            return Reply("شناسه پست کانال معتبر نیست.", done=True)
        if action == "tgedit":
            return (
                "flow",
                "content:tg_edit",
                {"queue_id": raw_id},
                Reply(
                    "✏️ اصلاح مورد نظرت برای کپشن این پست کانال رو بنویس "
                    "(مثلاً: کوتاه‌ترش کن، لحنش رو خودمونی‌تر کن، یا روی تناژ نود تأکید کن):"
                ),
            )
        if action == "tgreel":
            return (
                "flow",
                "content:tg_reel",
                {"queue_id": raw_id},
                Reply(
                    "🎬 لینک ریلز مرتبط اینستاگرام برای این محصول رو بفرست "
                    "(مثلاً https://www.instagram.com/reel/...)؛\n"
                    "یا اگر نمی‌خواهی دکمه ریلز داشته باشد، بنویس «حذف»:"
                ),
            )
        n8n_action = "PUBLISH_NOW" if action == "tgpub" else "CANCEL"
        ok, msg = await bridge.post_to_n8n(
            bridge.settings()["tg_admin_webhook"],
            {
                "action": n8n_action,
                "queue_id": raw_id,
                "admin_chat_id": str(chat_id or ""),
                "approved_by": user.get("name") or user.get("username") or "admin",
            },
        )
        if not ok:
            return Reply(f"❌ ارسال به n8n ناموفق بود: {msg}", done=True)
        if action == "tgpub":
            return Reply("🚀 دستور انتشار فوری به n8n ارسال شد! نتیجه انتشار تا چند ثانیه دیگر اعلام می‌شود.", done=True)
        return Reply("🗑 این پست از صف انتشار خودکار کانال لغو شد.", done=True)

    if not raw_id.isdigit():
        return Reply("دکمه نامعتبر است.", done=True)
    art_id = int(raw_id)
    article = db.get_article(art_id)
    if not article:
        return Reply("این مورد دیگر وجود ندارد.", done=True)

    if action == "card":
        return Reply(format_review_message(article), buttons=_approval_button_rows(article), done=True)

    if action == "write":
        ok, msg = await start_production(art_id, user=user)
        if not ok:
            return Reply(f"❌ {msg}", done=True)
        return Reply(
            f"✍️ نگارش «{article['title']}» شروع شد!\n"
            "پس از تکمیل کنترل کیفیت، پیش‌نویس برای تأیید شما ارسال می‌شود.",
            done=True,
        )

    if action == "approve":
        ok, msg = await apply_decision(art_id, "APPROVE", user=user)
        if not ok:
            return Reply(f"❌ {msg}", done=True)
        return Reply(f"✅ تأیید انتشار برای «{article['title']}» به n8n ارسال شد.", done=True)

    if action == "reject":
        ok, msg = await apply_decision(art_id, "REJECT", user=user)
        if not ok:
            return Reply(f"❌ {msg}", done=True)
        return Reply(f"🗑 پیش‌نویس «{article['title']}» رد شد و به n8n اطلاع داده شد.", done=True)

    if action == "undo":
        restored = await media_slots.restore_previous_revision(art_id)
        return Reply(
            f"↩️ نسخه قبلی مقاله «{restored['title']}» با موفقیت در وردپرس و پنل بازگردانی شد!\n"
            f"👁 پیش‌نمایش: {restored.get('preview_url') or ''}",
            done=True,
        )

    if action == "images":
        art = media_slots.ensure_article_slots(art_id)
        slots = art.get("images") or []
        next_slot = next((s["slot"] for s in slots if not s.get("uploaded")), slots[0]["slot"] if slots else "cover")
        text, buttons = _format_slots_prompt_guide(art, next_slot)
        return (
            "flow",
            "content:blog_images",
            {"article_id": art_id, "active_slot": next_slot},
            Reply(text, buttons=buttons),
        )

    if action == "revise":
        return (
            "flow",
            "content:revise",
            {"article_id": art_id, "title": article["title"]},
            Reply(f"✏️ اصلاحات مورد نظرتان برای مقاله «{article['title']}» را بنویسید و بفرستید:"),
        )

    return Reply("عملیات ناشناخته است.", done=True)


def queue_report() -> str:
    articles = db.list_articles(limit=8)
    if not articles:
        return "📝 هنوز هیچ پیش‌نویس یا مقاله‌ای از طریق سیستم تولید محتوا ثبت نشده است."
    st = db.stats()
    lines = [
        (
            f"📝 وضعیت صف بلاگ آیکو (منتظر تأیید: {st['pending_approval']} | "
            f"پیشنهاد موضوع: {st['pending_topic']} | منتشرشده: {st['published']})"
        ),
        f"💰 مجموع هزینه OpenRouter: ${st['total_cost_usd']:.4f}\n",
    ]
    for a in articles:
        lines.append(f"• #{a['id']} {STATUS_FA.get(a['status'], a['status'])} — {a['title'][:55]}")
    return "\n".join(lines)


class ImageSlotsFlow(Flow):
    label = "🖼 پرامپت و عکس‌های مقاله"

    def start(self, user: dict, state: dict) -> Reply:
        active_statuses = ("pending_approval", "revision_requested", "published")
        candidates = [
            a for a in db.list_articles(limit=15)
            if a.get("wp_post_id") and a.get("status") in active_statuses
        ]
        if not candidates:
            return Reply("هیچ پیش‌نویس فعالی برای افزودن عکس وجود ندارد.", done=True)
        buttons = []
        for a in candidates[:6]:
            done, total = _slot_counts(a)
            buttons.append([(f"#{a['id']} ({done}/{total} عکس) {a['title'][:28]}", f"pick:{a['id']}")])
        return Reply("برای کدام مقاله می‌خواهید پرامپت بگیرید یا عکس ارسال کنید؟", buttons=buttons)

    def handle(
        self,
        user: dict,
        state: dict,
        text: str | None = None,
        data: str | None = None,
        file_bytes: bytes | None = None,
        file_name: str | None = None,
    ) -> Reply:
        if not state.get("article_id"):
            picked = botkit.button_arg(data, "pick")
            if not picked or not picked.isdigit():
                return Reply("لطفاً یکی از مقاله‌ها را از دکمه‌های زیر انتخاب کنید.")
            art = media_slots.ensure_article_slots(int(picked))
            slots = art.get("images") or []
            active_slot = next((s["slot"] for s in slots if not s.get("uploaded")), slots[0]["slot"] if slots else "cover")
            state["article_id"] = art["id"]
            state["active_slot"] = active_slot
            guide_text, buttons = _format_slots_prompt_guide(art, active_slot)
            return Reply(guide_text, buttons=buttons)

        art_id = int(state["article_id"])
        if data == "done:1":
            art = media_slots.ensure_article_slots(art_id)
            done, total = _slot_counts(art)
            preview = art.get("preview_url") or ""
            return Reply(
                f"✅ مدیریت عکس‌های مقاله «{art['title']}» بسته شد ({done} از {total} عکس ثبت شده).\n"
                + (f"👁 پیش‌نمایش در سایت:\n{preview}\n\n" if preview else "\n")
                + "از دکمه‌های زیر می‌توانی مقاله را تأیید و منتشر کنی یا اصلاح بفرستی:",
                buttons=_approval_button_rows(art),
                done=True,
            )

        picked_slot = botkit.button_arg(data, "slot")
        if picked_slot:
            art = media_slots.ensure_article_slots(art_id)
            slot_obj = next((s for s in (art.get("images") or []) if s["slot"] == picked_slot), None)
            if not slot_obj:
                return Reply("این جایگاه معتبر نیست.")
            state["active_slot"] = picked_slot
            _, buttons = _format_slots_prompt_guide(art, picked_slot)
            return Reply(
                f"🎯 جایگاه انتخاب‌شده: «{slot_obj['label_fa']}» ({slot_obj.get('aspect_ratio') or '4:3'})\n\n"
                f"🤖 پرامپت ChatGPT / Gemini:\n{slot_obj['ai_prompt']}\n\n"
                f"📌 جست‌وجوی Pinterest:\n{slot_obj.get('pinterest_query') or '-'}\n\n"
                "📤 حالا عکس این بخش را مستقیم همین‌جا بفرستید (به‌صورت Photo یا File):",
                buttons=buttons,
            )

        if file_bytes:
            slot_key = state.get("active_slot") or "cover"
            updated = asyncio.run(
                media_slots.upload_slot_image(art_id, slot_key, file_bytes, file_name or "telegram.jpg")
            )
            slots = updated.get("images") or []
            uploaded_slot = next((s for s in slots if s["slot"] == slot_key), {"label_fa": slot_key})
            remaining = [s for s in slots if not s.get("uploaded")]
            done_count = len(slots) - len(remaining)
            if not remaining:
                preview = updated.get("preview_url") or ""
                return Reply(
                    f"🎉 عکس «{uploaded_slot['label_fa']}» به WebP تبدیل و در وردپرس جاگذاری شد!\n"
                    f"✅ هر {len(slots)} عکس مقاله کامل شد.\n\n"
                    + (f"👁 پیش‌نمایش نهایی مقاله با عکس‌ها:\n{preview}\n\n" if preview else "")
                    + "در صورت رضایت، همین زیر روی «✅ تأیید و انتشار نهایی» بزن:",
                    buttons=_approval_button_rows(updated),
                    done=True,
                )
            next_slot = remaining[0]
            state["active_slot"] = next_slot["slot"]
            _, buttons = _format_slots_prompt_guide(updated, next_slot["slot"])
            return Reply(
                f"✅ عکس «{uploaded_slot['label_fa']}» با موفقیت در پیش‌نویس وردپرس قرار گرفت! ({done_count} از {len(slots)})\n\n"
                f"👉 عکس بعدی: «{next_slot['label_fa']}» [{next_slot.get('aspect_ratio') or '4:3'}]\n"
                f"🤖 Prompt:\n{next_slot['ai_prompt']}\n\n"
                "📤 عکس بعدی را بفرستید یا «✔️ اتمام عکس‌ها» را بزنید:",
                buttons=buttons,
            )

        art = media_slots.ensure_article_slots(art_id)
        _, buttons = _format_slots_prompt_guide(art, state.get("active_slot") or "cover")
        return Reply(
            "📤 لطفاً فایل عکس را مستقیم در چت بفرستید، یا از دکمه‌های زیر جایگاه دیگری انتخاب کنید:",
            buttons=buttons,
        )


class ReviseFlow(Flow):
    label = "✏️ ثبت اصلاحیه مقاله"

    def start(self, user: dict, state: dict) -> Reply:
        pending = db.list_articles(status="pending_approval", limit=5)
        if not pending:
            return Reply("هیچ پیش‌نویسی در صف انتظار تأیید نیست.", done=True)
        buttons = [[(f"#{a['id']} {a['title'][:36]}", f"pick:{a['id']}")] for a in pending]
        return Reply("کدام پیش‌نویس نیاز به اصلاح دارد؟", buttons=buttons)

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None) -> Reply:
        if not state.get("article_id"):
            picked = botkit.button_arg(data, "pick")
            if not picked or not picked.isdigit():
                return Reply("لطفاً یکی از مقاله‌ها را انتخاب کنید.")
            art = db.get_article(int(picked))
            if not art:
                return Reply("مقاله پیدا نشد.", done=True)
            state["article_id"] = art["id"]
            state["title"] = art["title"]
            return Reply(f"✏️ اصلاحات مورد نظرتان برای «{art['title']}» را بنویسید:")

        note = (text or "").strip()
        if len(note) < 3:
            return Reply("لطفاً توضیح کوتاه و واضحی برای اصلاح بنویسید.")
        ok, msg = asyncio.run(apply_decision(state["article_id"], "REQUEST_CHANGES", user=user, feedback=note, from_worker_thread=True))
        if not ok:
            return Reply(f"❌ {msg}", done=True)
        return Reply(
            f"✏️ درخواست اصلاح برای «{state['title']}» به n8n ارسال شد.\n"
            "پس از ویرایش، پیش‌نمایش جدید دوباره ارسال می‌شود.",
            done=True,
        )


class NewArticleFlow(Flow):
    label = "✨ تولید مقاله جدید"

    def start(self, user: dict, state: dict) -> Reply:
        return Reply(
            "می‌خواهید سیستم موضوعات جدید پیشنهاد دهد یا مستقیم یک موضوع دلخواه بنویسید؟",
            buttons=[
                [("🔍 کشف موضوعات پیشنهادی", "mode:auto")],
                [("✍️ نگارش مستقیم موضوع دلخواه", "mode:custom")],
            ],
        )

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None) -> Reply:
        if data == "mode:auto":
            ok, msg = asyncio.run(bridge.post_to_n8n(
                bridge.settings()["trigger_webhook"],
                {"mode": "discover", "requested_by": user.get("name") or "admin"},
            ))
            return Reply("✅ کشف موضوع در n8n شروع شد! به‌زودی پیشنهادها ارسال می‌شوند." if ok else f"❌ {msg}", done=True)
        if data == "mode:custom":
            state["awaiting_topic"] = True
            return Reply("✍️ عنوان یا کلمه کلیدی اصلی مقاله جدید را بنویسید:")
        if state.get("awaiting_topic"):
            topic = (text or "").strip()
            if len(topic) < 3:
                return Reply("لطفاً یک موضوع واضح بنویسید.")
            saved = db.save_topic_candidates([{"title": topic, "focus_keyword": topic, "search_intent": "آموزشی / راهنمای انتخاب"}])
            if not saved:
                return Reply("❌ ذخیره موضوع ناموفق بود.", done=True)
            ok, msg = asyncio.run(start_production(saved[0]["id"], user=user))
            return Reply(f"✅ نگارش مقاله «{topic}» در n8n شروع شد!" if ok else f"❌ {msg}", done=True)
        return Reply("لطفاً یکی از گزینه‌ها را انتخاب کنید.")


class ArticleQueueFlow(Flow):
    label = "📝 صف مقالات بلاگ"

    def start(self, user: dict, state: dict) -> Reply:
        articles = db.list_articles(limit=8)
        if not articles:
            return Reply("📝 هنوز هیچ پیش‌نویس یا مقاله‌ای ثبت نشده است.", done=True)
        buttons: list[list[tuple[str, str]]] = []
        for a in articles[:6]:
            st_icon = STATUS_FA.get(a["status"], a["status"]).split()[0]
            if a["status"] == "pending_topic":
                buttons.append([(f"✍️ نگارش #{a['id']}: {a['title'][:28]}", f"content:write:{a['id']}")])
            else:
                buttons.append([(f"{st_icon} مدیریت #{a['id']}: {a['title'][:28]}", f"content:card:{a['id']}")])
        return Reply(
            queue_report() + "\n\n👇 روی هر مقاله بزن تا دکمه‌های تأیید انتشار، عکس‌ها و اصلاحیه باز شود:",
            buttons=buttons,
            done=True,
        )

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None) -> Reply:
        return self.start(user, state)


class EditChannelPostFlow(Flow):
    label = "✏️ ویرایش پست کانال"

    def start(self, user: dict, state: dict) -> Reply:
        return Reply("برای ویرایش پست کانال، روی دکمه «✏️ اصلاح کپشن» زیر همان کارت پیش‌نمایش در ربات بزنید.", done=True)

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None, chat_id=None) -> Reply:
        qid = (state.get("queue_id") or "").strip()
        if not qid:
            return Reply("شناسه پست پیدا نشد؛ دوباره از زیر کارت پیش‌نمایش دکمه اصلاح را بزنید.", done=True)
        note = (text or "").strip()
        if len(note) < 3:
            return Reply("لطفاً توضیح کوتاهی برای اصلاح کپشن بنویسید:")
        ok, msg = asyncio.run(
            bridge.post_to_n8n(
                bridge.settings()["tg_admin_webhook"],
                {
                    "action": "EDIT",
                    "queue_id": qid,
                    "feedback": note,
                    "admin_chat_id": str(chat_id or ""),
                    "approved_by": user.get("name") or "admin",
                },
            )
        )
        if not ok:
            return Reply(f"❌ ارسال اصلاحیه به n8n ناموفق بود: {msg}", done=True)
        return Reply("✏️ اصلاحیه برای هوش مصنوعی ارسال شد؛ چند لحظه دیگر پیش‌نمایش جدید برایت می‌آید.", done=True)


class NewChannelPostFlow(Flow):
    label = "📢 پست جدید کانال تلگرام"

    def start(self, user: dict, state: dict) -> Reply:
        return Reply(
            "چه نوع پستی برای کانال @Aiko_Cosmetics آماده کنم؟",
            buttons=[
                [("🎲 انتخاب هوشمند سردبیر (متنوع)", "fmt:AUTO")],
                [("📸 آلبوم سواچ محصول", "fmt:F1_ALBUM"), ("👜 ست Aiko Selection", "fmt:F5_PACK")],
                [("📊 دوئل نظرسنجی + ریپلای", "fmt:F3_POLL"), ("🫣 نکته اسپویلردار", "fmt:F4_SPOILER")],
                [("💬 نکته رفیقانه (بدون تبلیغ)", "fmt:F2_MICRO_TIP"), ("📖 پل مجله و اینستاگرام", "fmt:F7_JOURNAL_IG")],
            ],
        )

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None) -> Reply:
        picked = botkit.button_arg(data, "fmt")
        if picked:
            payload: dict = {"requested_by": user.get("name") or "admin"}
            if picked != "AUTO":
                payload["forced_format"] = picked
            ok, msg = asyncio.run(bridge.post_to_n8n(bridge.settings()["tg_generate_webhook"], payload))
            if not ok:
                return Reply(f"❌ {msg}", done=True)
            return Reply(
                "✅ سردبیر تلگرام آیکو در n8n شروع به کار کرد!\n"
                "تا چند ثانیه دیگر پیش‌نمایش پست (با مهلت ۴۵ دقیقه‌ای اتوپایلوت) برایت ارسال می‌شود.",
                done=True,
            )
        return Reply("لطفاً یکی از فرمت‌های بالا را انتخاب کنید.")


class RawVideoStudioFlow(Flow):
    label = "🎬 ویدیوی خام ← پست کانال"

    def start(self, user: dict, state: dict) -> Reply:
        return Reply(
            "🎬 یک ویدیوی خام کوتاه (مثلاً ۱۰ ثانیه تست سواچ با گوشی) بفرست و توی کپشنش اسم یا کد محصول رو بنویس "
            "(یا اول ویدیو رو بفرست و بعد اسمش رو بگو):"
        )

    def handle(
        self,
        user: dict,
        state: dict,
        text: str | None = None,
        data: str | None = None,
        video_file_id: str | None = None,
        chat_id=None,
    ) -> Reply:
        if video_file_id:
            state["video_file_id"] = video_file_id
        hint = (text or "").strip()
        if hint:
            state["product_hint"] = hint

        if not state.get("video_file_id"):
            return Reply("📤 اول فایل ویدیوی خام را همین‌جا در چت بفرست:")
        if not state.get("product_hint"):
            return Reply("✍️ ویدیو دریافت شد! حالا اسم یا مدل محصولی که تو ویدیو هست رو بنویس (مثلاً: تینت روود راسپبری یا رژ کیکو ۱۰۳):")

        ok, msg = asyncio.run(
            bridge.post_to_n8n(
                bridge.settings()["tg_admin_webhook"],
                {
                    "action": "RAW_VIDEO",
                    "video_file_id": state["video_file_id"],
                    "product_hint": state["product_hint"],
                    "admin_chat_id": str(chat_id or ""),
                    "approved_by": user.get("name") or "admin",
                },
            )
        )
        if not ok:
            return Reply(f"❌ ارسال ویدیو به n8n ناموفق بود: {msg}", done=True)
        return Reply(
            "🎬 ویدیو و نام محصول برای استودیو n8n ارسال شد (بدون مصرف ترافیک آپلود مجدد)!\n"
            "الان اطلاعات واقعی کالا از سایت خوانده می‌شود و پیش‌نمایش آماده تأیید برایت برمی‌گردد.",
            done=True,
        )


class AttachReelFlow(Flow):
    label = "🎬 لینک ریلز مرتبط"

    def start(self, user: dict, state: dict) -> Reply:
        return Reply("برای افزودن لینک ریلز، روی دکمه «🎬 لینک ریلز مرتبط» زیر همان کارت پیش‌نمایش در ربات بزنید.", done=True)

    def handle(self, user: dict, state: dict, text: str | None = None, data: str | None = None, chat_id=None) -> Reply:
        qid = (state.get("queue_id") or "").strip()
        if not qid:
            return Reply("شناسه پست پیدا نشد؛ دوباره از زیر کارت پیش‌نمایش دکمه لینک ریلز را بزنید.", done=True)
        raw = (text or "").strip()
        if raw in ("حذف", "پاک", "ندارد", "none", "-"):
            reel_url = ""
        elif "instagram.com/" in raw.lower() or "instagr.am/" in raw.lower():
            reel_url = raw.split()[0]
        else:
            return Reply("لطفاً یک لینک معتبر اینستاگرام (مثل https://www.instagram.com/reel/...) بفرستید یا بنویسید «حذف»:")
        ok, msg = asyncio.run(
            bridge.post_to_n8n(
                bridge.settings()["tg_admin_webhook"],
                {
                    "action": "SET_REEL",
                    "queue_id": qid,
                    "reel_url": reel_url,
                    "admin_chat_id": str(chat_id or ""),
                    "approved_by": user.get("name") or "admin",
                },
            )
        )
        if not ok:
            return Reply(f"❌ ارسال لینک ریلز به n8n ناموفق بود: {msg}", done=True)
        if reel_url:
            return Reply("🎬 لینک ریلز مرتبط برای پست ثبت شد؛ دکمه ریلز زیر پست قرار می‌گیرد.", done=True)
        return Reply("✅ دکمه ریلز حذف شد؛ پست فقط با آیدی اینستاگرام در فوتر منتشر می‌شود.", done=True)


BOT_COMMANDS = {
    "tg_new": NewChannelPostFlow(),
    "tg_video": RawVideoStudioFlow(),
    "tg_edit": EditChannelPostFlow(),
    "tg_reel": AttachReelFlow(),
    "blog_queue": ArticleQueueFlow(),
    "blog_new": NewArticleFlow(),
    "blog_images": ImageSlotsFlow(),
    "revise": ReviseFlow(),
}
