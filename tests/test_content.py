"""Tests for the blog content automation module (HMAC bridge, Iran crawler, AI image slots, Telegram approval)."""
import io
import json

import pytest
from PIL import Image

from app.modules.content import approval, bridge, crawler, db, media_slots


def _signed_headers(payload: dict, secret: str) -> tuple[bytes, dict]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return raw, {
        "Content-Type": "application/json",
        "X-Aiko-Signature": bridge.sign_bytes(raw, secret),
    }


def test_hmac_bridge_rejects_invalid_signature(owner):
    assert owner.put("/api/content/settings", json={"bridge_secret": "super-secret-123"}, headers={"X-Aiko": "1"}).status_code == 200
    r = owner.post("/api/content/internal/review-request", json={"pipeline_run_id": "run-1", "title": "تست"})
    assert r.status_code == 401


def test_review_request_idempotent_and_sends_telegram_card(owner, monkeypatch):
    secret = "test-bridge-secret-xyz"
    assert owner.put(
        "/api/content/settings",
        json={"bridge_secret": secret, "n8n_base_url": "https://n8n.infinitcode.ir"},
        headers={"X-Aiko": "1"},
    ).status_code == 200

    sent_cards = []

    async def fake_send_card(article):
        sent_cards.append(article)
        return True, "ارسال شد"

    monkeypatch.setattr(approval, "send_approval_card", fake_send_card)

    payload = {
        "pipeline_run_id": "guide-blush-2026-12-04",
        "wp_post_id": 701,
        "title": "راهنمای انتخاب رژگونه ماندگار برای پوست چرب",
        "seo_title": "بهترین رژگونه برای پوست چرب | آیکو",
        "meta_description": "راهنمای عملی انتخاب و زدن رژگونه ماندگار برای پوست چرب همراه با محصولات موجود آیکو.",
        "slug": "long-lasting-blush-oily-skin",
        "focus_keyword": "رژگونه برای پوست چرب",
        "search_intent": "آموزشی / انتخاب محصول",
        "category": "آرایش و ترندها",
        "preview_url": "https://aikocosmetics.ir/?p=701&aiko_preview=abc123",
        "products": [{"id": 276, "name": "رژگونه پودری کیکو"}],
        "images": [{"url": "https://aikocosmetics.ir/wp-content/uploads/blush.webp", "alt": "رژگونه پودری"}],
        "sources": [{"title": "Allure", "url": "https://allure.com/test"}],
        "qc_status": "PASS",
        "cost_usd": 0.0125,
    }
    raw, headers = _signed_headers(payload, secret)
    r1 = owner.post("/api/content/internal/review-request", content=raw, headers=headers)
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["telegram_sent"] is True
    assert len(sent_cards) == 1

    # Re-sending same pipeline_run_id updates the existing row instead of duplicating
    payload2 = {**payload, "is_revision": True, "cost_usd": 0.018}
    raw2, headers2 = _signed_headers(payload2, secret)
    r2 = owner.post("/api/content/internal/review-request", content=raw2, headers=headers2)
    assert r2.status_code == 200
    assert r2.json()["article"]["id"] == body1["article"]["id"]
    assert r2.json()["article"]["revision_count"] == 1

    msg = approval.format_review_message(r2.json()["article"])
    assert "راهنمای انتخاب رژگونه ماندگار" in msg
    assert "https://aikocosmetics.ir/?p=701&aiko_preview=abc123" in msg
    assert len(msg) < 4000


def test_crawler_extracts_structure_and_blocks_private_ips():
    ok, reason = crawler._is_safe_url("http://127.0.0.1:8020/admin")
    assert not ok and reason == "blocked_host"
    ok2, reason2 = crawler._is_safe_url("http://169.254.169.254/latest/meta-data")
    assert not ok2 and reason2 == "blocked_private_ip"

    sample_html = """
    <html><head><title>راهنمای کرم پودر</title>
    <meta name="description" content="نکات انتخاب کرم پودر مناسب">
    </head><body><nav>منو</nav><article>
    <h1>راهنمای انتخاب کرم پودر</h1><h2>پوست چرب</h2><p>برای پوست چرب مدل مات بهتر است.</p>
    </article><script>alert(1)</script></body></html>
    """
    out = crawler.extract_article_structure(sample_html, "https://example.ir/post")
    assert out["title"] == "راهنمای کرم پودر"
    assert out["meta_description"] == "نکات انتخاب کرم پودر مناسب"
    assert any(h["level"] == "h2" and h["text"] == "پوست چرب" for h in out["headings"])
    assert "alert(1)" not in out["text"]
    assert "پوست چرب" in out["text"]


@pytest.mark.anyio
async def test_telegram_inline_approve_and_revise_callbacks(owner, monkeypatch):
    art = db.upsert_review_request({
        "pipeline_run_id": "run-tg-1",
        "wp_post_id": 888,
        "title": "آموزش آرایش روزانه",
        "slug": "daily-makeup",
        "focus_keyword": "آرایش روزانه",
        "qc_status": "PASS",
    })
    posted = []

    async def fake_post(url, payload):
        posted.append((url, payload))
        return True, "ارسال شد"

    monkeypatch.setattr(bridge, "post_to_n8n", fake_post)

    # Approve via inline button callback
    user = {"id": 1, "name": "امیر", "is_admin": 1}
    reply = await approval.handle_inline_callback(user, f"content:approve:{art['id']}")
    assert reply.done is True
    assert "تأیید انتشار" in reply.text
    assert posted[-1][1]["decision"] == "APPROVE"
    assert posted[-1][1]["wp_post_id"] == 888
    assert db.get_article(art["id"])["status"] == "published"

    # Revise via inline button callback enters multi-step flow
    art2 = db.upsert_review_request({
        "pipeline_run_id": "run-tg-2",
        "wp_post_id": 889,
        "title": "روتین پوست خشک",
        "qc_status": "PASS_WITH_WARNINGS",
    })
    res = await approval.handle_inline_callback(user, f"content:revise:{art2['id']}")
    assert isinstance(res, tuple) and res[0] == "flow" and res[1] == "content:revise"
    assert res[2]["article_id"] == art2["id"]


def test_topics_intake_with_header_auth_and_panel_produce(owner, monkeypatch):
    secret = "native-header-secret-789"
    assert owner.put("/api/content/settings", json={"bridge_secret": secret}, headers={"X-Aiko": "1"}).status_code == 200

    async def fake_topics_card(topics):
        return True, "ارسال شد"

    posted = []

    async def fake_post(url, payload):
        posted.append((url, payload))
        return True, "ارسال شد"

    monkeypatch.setattr(approval, "send_topics_card", fake_topics_card)
    monkeypatch.setattr(bridge, "post_to_n8n", fake_post)

    # n8n native Header Auth (`X-Aiko-Secret`) without needing custom JS HMAC
    r = owner.post(
        "/api/content/internal/topics",
        json={"topics": [{"title": "مقایسه رژگونه کرمی و پودری", "focus_keyword": "رژگونه کرمی یا پودری", "search_intent": "مقایسه‌ای"}]},
        headers={"X-Aiko-Secret": secret},
    )
    assert r.status_code == 200
    topic_id = r.json()["topics"][0]["id"]

    # 1-click produce from Aiko Panel UI
    r2 = owner.post(f"/api/content/articles/{topic_id}/produce", headers={"X-Aiko": "1"})
    assert r2.status_code == 200
    assert r2.json()["article"]["status"] == "producing"
    assert posted[-1][0].endswith("/webhook/aiko-blog-produce")
    assert posted[-1][1]["focus_keyword"] == "رژگونه کرمی یا پودری"


def test_partial_revision_preserves_metadata_and_blocks_untitled_overwrite(owner):
    art = db.upsert_review_request({
        "pipeline_run_id": "run-rev-safe",
        "wp_post_id": 653,
        "title": "روتین کامل استفاده از رژ لب مایع مات",
        "seo_title": "روتین رژ لب مایع مات | آیکو",
        "meta_description": "راهنمای کامل جلوگیری از ترک‌خوردن رژ لب مایع مات.",
        "slug": "guide-matte-liquid-lipstick",
        "focus_keyword": "رژ لب مایع مات",
        "products": [{"id": 101, "name": "رژ لب کیکو"}],
        "images": media_slots.build_default_slots(
            title="روتین کامل استفاده از رژ لب مایع مات",
            slug="guide-matte-liquid-lipstick",
            focus_keyword="رژ لب مایع مات",
        ),
        "sources": [{"title": "Byrdie", "url": "https://byrdie.com/lip"}],
        "qc_status": "PASS",
    })
    # Partial revision payload (like z4-resend-review) + accidental "بدون عنوان"
    rev = db.upsert_review_request({
        "pipeline_run_id": "run-rev-safe",
        "wp_post_id": 653,
        "title": "بدون عنوان",
        "meta_description": "توضیح جدید اصلاح‌شده",
        "is_revision": True,
    })
    assert rev["id"] == art["id"]
    assert rev["title"] == "روتین کامل استفاده از رژ لب مایع مات"
    assert rev["slug"] == "guide-matte-liquid-lipstick"
    assert rev["focus_keyword"] == "رژ لب مایع مات"
    assert len(rev["products"]) == 1
    assert len(rev["images"]) == 3
    assert len(rev["sources"]) == 1
    assert rev["meta_description"] == "توضیح جدید اصلاح‌شده"
    assert rev["revision_count"] == 1


def test_gutenberg_slot_injection_and_idempotent_replacement():
    html_with_marker = (
        "<!-- wp:paragraph --><p>مقدمه</p><!-- /wp:paragraph -->\n"
        "<!-- AIKO_IMAGE_SLOT_1 -->\n"
        "<!-- wp:heading --><h2 class=\"wp-block-heading\">بخش دوم</h2><!-- /wp:heading -->"
    )
    placed1 = media_slots.inject_or_replace_slot_html(
        html_with_marker,
        "slot_1",
        media_id=901,
        image_url="https://aikocosmetics.ir/wp-content/uploads/s1.webp",
        alt_fa="بافت رژ لب مات",
    )
    assert "AIKO_IMAGE_SLOT_1" not in placed1
    assert 'data-aiko-slot="slot_1"' in placed1
    assert "wp-image-901" in placed1

    # Re-uploading slot_1 replaces media 901 cleanly instead of duplicating figures
    replaced1 = media_slots.inject_or_replace_slot_html(
        placed1,
        "slot_1",
        media_id=902,
        image_url="https://aikocosmetics.ir/wp-content/uploads/s1-v2.webp",
        alt_fa="نسخه دوم عکس",
    )
    assert replaced1.count('data-aiko-slot="slot_1"') == 1
    assert "wp-image-902" in replaced1
    assert "wp-image-901" not in replaced1

    # Markerless legacy HTML inserts cleanly before section 2 heading
    legacy_html = (
        "<!-- wp:heading --><h2 class=\"wp-block-heading\">بخش اول</h2><!-- /wp:heading -->\n"
        "<!-- wp:paragraph --><p>متن اول</p><!-- /wp:paragraph -->\n"
        "<!-- wp:heading --><h2 class=\"wp-block-heading\">بخش دوم</h2><!-- /wp:heading -->"
    )
    legacy_placed = media_slots.inject_or_replace_slot_html(
        legacy_html,
        "slot_1",
        media_id=950,
        image_url="https://aikocosmetics.ir/wp-content/uploads/leg.webp",
        alt_fa="عکس میانی",
    )
    assert legacy_placed.index('data-aiko-slot="slot_1"') < legacy_placed.index("بخش دوم")


def _sample_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1600, 900), color=(218, 175, 165)).save(buf, format="PNG")
    return buf.getvalue()


def test_panel_upload_slot_image_and_telegram_photo_flow(owner, monkeypatch):
    art = db.upsert_review_request({
        "pipeline_run_id": "run-img-slots-1",
        "wp_post_id": 657,
        "title": "راهنمای خرید لیپ پلامپر و لیپ گلاس",
        "slug": "lip-plumper-gloss-guide",
        "focus_keyword": "لیپ پلامپر",
        "qc_status": "PASS",
    })
    wp_calls = []
    wp_state = {
        "content": (
            "<!-- wp:paragraph --><p>مقدمه</p><!-- /wp:paragraph -->\n"
            "<!-- AIKO_IMAGE_SLOT_1 -->\n"
            "<!-- wp:heading --><h2>بخش دوم</h2><!-- /wp:heading -->"
        ),
        "featured_media": 0,
    }

    async def fake_wp_mcp(tool_name: str, arguments: dict):
        wp_calls.append((tool_name, arguments))
        if tool_name == "wp_upload_media":
            assert arguments["filename"].endswith(".webp")
            return {"id": 500 + len(wp_calls), "source_url": f"https://aikocosmetics.ir/uploads/{arguments['filename']}"}
        if tool_name == "wp_get_post_full":
            return {"post": {"id": arguments["id"], "content": {"raw": wp_state["content"]}}}
        if tool_name == "wp_update_post":
            if "featured_media" in arguments:
                wp_state["featured_media"] = arguments["featured_media"]
            if "content" in arguments:
                wp_state["content"] = arguments["content"]
            return {"id": arguments["post_id"]}
        return {}

    monkeypatch.setattr(media_slots, "wp_mcp_call", fake_wp_mcp)

    # 1) Upload cover from Panel API
    r_cov = owner.post(
        f"/api/content/articles/{art['id']}/images/cover",
        files={"file": ("cover.png", _sample_png_bytes(), "image/png")},
        headers={"X-Aiko": "1"},
    )
    assert r_cov.status_code == 200
    slots_after_cov = r_cov.json()["article"]["images"]
    assert slots_after_cov[0]["slot"] == "cover" and slots_after_cov[0]["uploaded"] is True
    assert wp_state["featured_media"] > 0

    # 2) Continue uploading slot_1 directly via Telegram ImageSlotsFlow
    user = {"id": 1, "name": "امیر", "is_admin": 1}
    flow = approval.ImageSlotsFlow()
    st = {"article_id": art["id"], "active_slot": "slot_1"}
    reply = flow.handle(user, st, file_bytes=_sample_png_bytes(), file_name="chatgpt-slot1.png")
    assert reply.done is False
    assert st["active_slot"] == "slot_2"
    assert 'data-aiko-slot="slot_1"' in wp_state["content"]

    # 3) Upload final slot_2 in Telegram -> flow finishes cleanly
    reply2 = flow.handle(user, st, file_bytes=_sample_png_bytes(), file_name="chatgpt-slot2.png")
    assert reply2.done is True
    assert "هر 3 عکس مقاله کامل شد" in reply2.text



@pytest.mark.anyio
async def test_telegram_channel_autopilot_callbacks_and_raw_video_flow(owner, monkeypatch):
    posted = []

    async def fake_post(url, payload):
        posted.append((url, payload))
        return True, "ارسال شد"

    monkeypatch.setattr(bridge, "post_to_n8n", fake_post)
    user = {"id": 1, "name": "امیر", "is_admin": 1}

    # 1) Immediate publish button
    r_pub = await approval.handle_inline_callback(user, "content:tgpub:tg-abc-123", chat_id=2047621589)
    assert r_pub.done is True
    assert posted[-1][0].endswith("/webhook/aiko-tg-admin")
    assert posted[-1][1]["action"] == "PUBLISH_NOW"
    assert posted[-1][1]["queue_id"] == "tg-abc-123"
    assert posted[-1][1]["admin_chat_id"] == "2047621589"

    # 2) Cancel button
    r_can = await approval.handle_inline_callback(user, "content:tgcancel:tg-abc-123", chat_id=2047621589)
    assert r_can.done is True
    assert posted[-1][1]["action"] == "CANCEL"

    # 3) Edit button transitions into tg_edit flow (executed in worker thread by bot.py)
    import asyncio
    r_ed = await approval.handle_inline_callback(user, "content:tgedit:tg-abc-123", chat_id=2047621589)
    assert isinstance(r_ed, tuple) and r_ed[1] == "content:tg_edit"
    ed_reply = await asyncio.to_thread(
        approval.EditChannelPostFlow().handle,
        user, r_ed[2], text="کوتاه‌ترش کن و روی فینیش گلاسی تاکید کن", chat_id=2047621589,
    )
    assert ed_reply.done is True
    assert posted[-1][1]["action"] == "EDIT"
    assert "گلاسی" in posted[-1][1]["feedback"]

    # 4) Raw phone video flow (zero bandwidth file_id pass-through)
    vflow = approval.RawVideoStudioFlow()
    vst = {}
    step1 = await asyncio.to_thread(vflow.handle, user, vst, video_file_id="BAACAgQAAxkBAAITestVideoFileId99", chat_id=2047621589)
    assert step1.done is False
    step2 = await asyncio.to_thread(vflow.handle, user, vst, text="تینت روود شید راسپبری", chat_id=2047621589)
    assert step2.done is True
    assert posted[-1][1]["action"] == "RAW_VIDEO"
    assert posted[-1][1]["video_file_id"] == "BAACAgQAAxkBAAITestVideoFileId99"
    assert posted[-1][1]["product_hint"] == "تینت روود شید راسپبری"

    # 5) Attach related Instagram Reel URL button
    r_reel = await approval.handle_inline_callback(user, "content:tgreel:tg-abc-123", chat_id=2047621589)
    assert isinstance(r_reel, tuple) and r_reel[1] == "content:tg_reel"
    reel_reply = await asyncio.to_thread(
        approval.AttachReelFlow().handle,
        user, r_reel[2], text="https://www.instagram.com/reel/C9AbCdEf123/", chat_id=2047621589,
    )
    assert reel_reply.done is True
    assert posted[-1][1]["action"] == "SET_REEL"
    assert posted[-1][1]["reel_url"] == "https://www.instagram.com/reel/C9AbCdEf123/"


@pytest.mark.anyio
async def test_wp_mcp_call_uses_iran_proxy_and_retries(owner, monkeypatch):
    monkeypatch.setenv("IRAN_PROXY_URL", "http://iran-proxy:1081")
    monkeypatch.setattr(
        bridge,
        "settings",
        lambda: {"wp_mcp_url": "https://aikocosmetics.ir/wp-json/easy-mcp-ai/v1/mcp", "wp_mcp_token": "wpmcp_test"},
    )
    seen_proxies = []
    attempts = {"n": 0}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"result": {"content": [{"text": json.dumps({"ok": True, "id": 42})}]}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            seen_proxies.append(kwargs.get("proxy"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise media_slots.httpx.ConnectError("transient proxy reset")
            return FakeResponse()

    monkeypatch.setattr(media_slots.httpx, "AsyncClient", FakeClient)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(media_slots.asyncio, "sleep", no_sleep)
    res = await media_slots.wp_mcp_call("wp_upload_media", {"filename": "a.webp"})
    assert res == {"ok": True, "id": 42}
    assert attempts["n"] == 2
    assert seen_proxies == ["http://iran-proxy:1081", "http://iran-proxy:1081"]


@pytest.mark.anyio
async def test_upload_slot_image_prefers_wp_rest_when_configured(owner, monkeypatch):
    art = db.upsert_review_request({
        "pipeline_run_id": "run-rest-upload-1",
        "wp_post_id": 710,
        "title": "راهنمای مداد لب زرشکی",
        "slug": "burgundy-lip-liner-guide",
        "focus_keyword": "مداد لب زرشکی",
        "qc_status": "PASS",
    })
    monkeypatch.setenv("WP_APP_USER", "aiko_admin")
    monkeypatch.setenv("WP_APP_PASSWORD", "app-pass-123")

    calls = []
    wp_state = {
        "featured_media": 0,
        "content": "<p>مقدمه</p>\n<!-- AIKO_IMAGE_SLOT_1 -->\n<h2>بخش دوم</h2>",
    }

    async def fake_rest(method, endpoint, *, content=None, json_body=None, extra_headers=None):
        calls.append((method, endpoint, bool(content), json_body))
        if method == "POST" and endpoint == "media":
            return {"id": 801, "source_url": "https://aikocosmetics.ir/wp-content/uploads/burgundy.webp"}
        if method == "POST" and endpoint == "media/801":
            return {"id": 801}
        if method == "GET" and endpoint.startswith("posts/710"):
            return {"id": 710, "content": {"raw": wp_state["content"]}}
        if method == "POST" and endpoint == "posts/710":
            if "featured_media" in (json_body or {}):
                wp_state["featured_media"] = json_body["featured_media"]
            if "content" in (json_body or {}):
                wp_state["content"] = json_body["content"]
            return {"id": 710}
        return {}

    monkeypatch.setattr(media_slots, "wp_rest_request", fake_rest)

    # Cover upload via WP REST
    res_cov = await media_slots.upload_slot_image(art["id"], "cover", _sample_png_bytes(), "cover.png")
    assert res_cov["images"][0]["uploaded"] is True
    assert wp_state["featured_media"] == 801

    # In-body slot upload via WP REST
    res_s1 = await media_slots.upload_slot_image(art["id"], "slot_1", _sample_png_bytes(), "s1.png")
    assert res_s1["images"][1]["uploaded"] is True
    assert 'data-aiko-slot="slot_1"' in wp_state["content"]
    assert any(m == "POST" and ep == "media" and has_bytes for m, ep, has_bytes, _ in calls)


@pytest.mark.anyio
async def test_article_queue_and_image_done_show_approval_buttons(owner):
    art = db.upsert_review_request({
        "pipeline_run_id": "run-btn-check-1",
        "wp_post_id": 715,
        "title": "بهترین رژگونه استیکی شیگلم",
        "slug": "best-sheglam-stick-blush",
        "focus_keyword": "رژگونه استیکی",
        "qc_status": "PASS",
    })
    user = {"id": 1, "name": "تینا", "is_admin": 1}

    # Queue flow returns interactive buttons for each article
    q_reply = approval.ArticleQueueFlow().start(user, {})
    assert q_reply.done is True
    flat_cbs = [cb for row in q_reply.buttons for _, cb in row]
    assert f"content:card:{art['id']}" in flat_cbs

    # Tapping content:card:<id> returns the approval buttons including approve
    card_reply = await approval.handle_inline_callback(user, f"content:card:{art['id']}")
    assert card_reply.done is True
    card_cbs = [cb for row in card_reply.buttons for _, cb in row]
    assert f"content:approve:{art['id']}" in card_cbs
    assert f"content:images:{art['id']}" in card_cbs

    # Closing ImageSlotsFlow also returns the approval buttons right below
    done_reply = approval.ImageSlotsFlow().handle(user, {"article_id": art["id"], "active_slot": "cover"}, data="done:1")
    assert done_reply.done is True
    done_cbs = [cb for row in done_reply.buttons for _, cb in row]
    assert f"content:approve:{art['id']}" in done_cbs
