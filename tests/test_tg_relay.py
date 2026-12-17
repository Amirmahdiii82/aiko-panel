"""Regression tests for /tg-relay/{method} — guaranteeing zero Telegram 400 Bad Request loops."""
import io
import json

import httpx
from PIL import Image


def _webp_rgba_bytes(width: int = 2600, height: int = 100) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGBA", (width, height), color=(230, 120, 150, 180))
    img.save(buf, format="WEBP", quality=80)
    return buf.getvalue()


def test_tg_relay_converts_webp_unicode_url_and_repairs_broken_html(client, monkeypatch):
    downloaded_urls = []
    downloaded_headers = []
    tg_requests = []

    webp_bytes = _webp_rgba_bytes(2600, 100)  # WebP + RGBA + >20:1 aspect ratio + >2048px width

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            downloaded_urls.append(str(url))
            hdrs = {**(self.kwargs.get("headers") or {}), **(kwargs.get("headers") or {})}
            downloaded_headers.append(hdrs)
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})

        async def post(self, url, **kwargs):
            tg_requests.append((str(url), kwargs))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    broken_caption = (
        "<b>تست <i>رژ لب</b></i> Vio &#۸۲۱۷; مدل A & B < ۲ عدد\n\n"
        '🔗 <a href="https://aikocosmetics.ir/product/%d8%b1%da%98…'
    )
    resp = client.post(
        "/tg-relay/sendPhoto",
        headers={"X-Aiko-Secret": "sec-123"},
        json={
            "chat_id": "@Aiko_Cosmetics",
            "photo": "https://aiko.infinitcode.ir/wp-uploads/2026/11/Vioʻ-گلف.webp",
            "caption": broken_caption,
            "parse_mode": "HTML",
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "   ", "url": "https://aikocosmetics.ir/product/رژ لب/?utm_source=telegram&utm_medium=channel"}],
                    [{"text": "لینک خراب", "url": ""}],
                ]
            },
        },
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    # 1) Downloaded from real aikocosmetics.ir URL with percent-encoded Unicode & browser User-Agent
    assert len(downloaded_urls) == 1
    assert downloaded_urls[0].startswith("https://aikocosmetics.ir/wp-content/uploads/2026/11/")
    assert "ʻ" not in downloaded_urls[0] and "گلف" not in downloaded_urls[0]
    assert "Mozilla/5.0" in downloaded_headers[0].get("User-Agent", "")

    # 2) Uploaded to Telegram as normalized RGB JPEG with aspect ratio <= 18 and max dimension <= 2048
    assert len(tg_requests) == 1
    tg_url, tg_kw = tg_requests[0]
    assert tg_url.endswith("/tg-bot/sendPhoto")
    fname, jpg_bytes, mime = tg_kw["files"]["photo"]
    assert fname.endswith(".jpg") and mime == "image/jpeg"
    out_img = Image.open(io.BytesIO(jpg_bytes))
    assert out_img.format == "JPEG" and out_img.mode == "RGB"
    assert max(out_img.size) <= 2048
    assert max(out_img.size) / min(out_img.size) <= 18.5

    # 3) Caption HTML has balanced tags, repaired numeric entity, escaped &/<, and stripped truncated trailing <a href=...
    sent_caption = tg_kw["data"]["caption"]
    assert "<b>تست <i>رژ لب</i></b>" in sent_caption
    assert "&#۸۲۱۷;" not in sent_caption
    assert "&amp;" in sent_caption and "&lt;" in sent_caption
    assert "<a href" not in sent_caption

    # 4) Inline keyboard dropped invalid empty-URL row, filled blank button text, and encoded Persian path
    sent_kb = json.loads(tg_kw["data"]["reply_markup"])
    assert len(sent_kb["inline_keyboard"]) == 1
    btn = sent_kb["inline_keyboard"][0][0]
    assert btn["text"].strip() != ""
    assert " " not in btn["url"] and "رژ" not in btn["url"]


def test_tg_relay_botguard_html_page_falls_back_to_send_message(client, monkeypatch):
    tg_calls = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            # Simulate Mizbanfa mfm-botguard-challenge returning HTTP 200 text/html instead of an image
            return httpx.Response(200, content=b"<html><body>mfm-botguard-challenge</body></html>", headers={"content-type": "text/html"})

        async def post(self, url, **kwargs):
            tg_calls.append((str(url), kwargs))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 202}})

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    resp = client.post(
        "/tg-relay/sendPhoto",
        headers={"X-Aiko-Secret": "sec-123"},
        json={
            "chat_id": "@Aiko_Cosmetics",
            "photo": "https://aiko.infinitcode.ir/wp-uploads/2026/11/blocked.webp",
            "caption": "<b>پست بدون توقف</b> با متن سالم",
            "parse_mode": "HTML",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["result"]["message_id"] == 202
    assert len(tg_calls) == 1
    assert tg_calls[0][0].endswith("/tg-bot/sendMessage")
    assert "پست بدون توقف" in tg_calls[0][1]["json"]["text"]


def test_tg_relay_media_group_skips_404_deduplicates_and_downgrades_to_send_photo(client, monkeypatch):
    webp_bytes = _webp_rgba_bytes(800, 800)
    tg_calls = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            if "missing.webp" in str(url):
                return httpx.Response(404, content=b"Not Found")
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})

        async def post(self, url, **kwargs):
            tg_calls.append((str(url), kwargs))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 303}})

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    resp = client.post(
        "/tg-relay/sendMediaGroup",
        headers={"X-Aiko-Secret": "sec-123"},
        json={
            "chat_id": "@Aiko_Cosmetics",
            "media": [
                {
                    "type": "photo",
                    "media": "https://aiko.infinitcode.ir/wp-uploads/missing.webp",
                    "caption": "<b>کپشن آلبوم</b>",
                    "parse_mode": "HTML",
                },
                {"type": "photo", "media": "https://aiko.infinitcode.ir/wp-uploads/ok.webp"},
                {"type": "photo", "media": "https://aikocosmetics.ir/wp-content/uploads/ok.webp"},
            ],
        },
    )
    assert resp.status_code == 200
    # 1 broken + 2 duplicates of same photo => 1 unique valid photo => downgraded cleanly to sendPhoto!
    assert len(tg_calls) == 1
    assert tg_calls[0][0].endswith("/tg-bot/sendPhoto")
    assert tg_calls[0][1]["data"]["caption"] == "<b>کپشن آلبوم</b>"


def test_tg_relay_skips_deleted_poll_reply_cleanly(client, monkeypatch):
    tg_calls = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            tg_calls.append((str(url), kwargs))
            return httpx.Response(
                400,
                json={"ok": False, "error_code": 400, "description": "Bad Request: message to be replied not found"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    resp = client.post(
        "/tg-relay/sendMessage",
        headers={"X-Aiko-Secret": "sec-123"},
        json={
            "chat_id": "@Aiko_Cosmetics",
            "text": "ریپلای روی نظرسنجی حذف‌شده",
            "parse_mode": "HTML",
            "reply_parameters": {"message_id": 33},
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["skipped"] == "reply_target_deleted"
    assert len(tg_calls) == 1


def test_tg_relay_retries_plain_text_and_numeric_chat_id_and_sanitizes_poll(client, monkeypatch):
    calls = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            payload = kwargs.get("json") or kwargs.get("data") or {}
            calls.append((str(url), dict(payload)))
            if str(url).endswith("/sendMessage"):
                if payload.get("chat_id") == "@Aiko_Cosmetics":
                    return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})
                if payload.get("parse_mode") == "HTML":
                    return httpx.Response(
                        400,
                        json={"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities: Unsupported start tag"},
                    )
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 404}})

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    r_msg = client.post(
        "/tg-relay/sendMessage",
        headers={"X-Aiko-Secret": "sec-123"},
        json={"chat_id": "@Aiko_Cosmetics", "text": "<b>سلام آیکو</b>", "parse_mode": "HTML"},
    )
    assert r_msg.status_code == 200
    assert calls[-1][1]["chat_id"] == "-1003992924073"
    assert "parse_mode" not in calls[-1][1]
    assert calls[-1][1]["text"] == "سلام آیکو"

    r_poll = client.post(
        "/tg-relay/sendPoll",
        headers={"X-Aiko-Secret": "sec-123"},
        json={
            "chat_id": "@Aiko_Cosmetics",
            "question": "<b>کدوم</b> بهتره؟ " + ("آ" * 350),
            "options": ["<b>گزینه اول</b>", "گزینه اول", "   ", "گ" * 140],
            "is_anonymous": False,
        },
    )
    assert r_poll.status_code == 200
    poll_sent = calls[-1][1]
    assert "<b>" not in poll_sent["question"] and len(poll_sent["question"]) <= 300
    assert len(poll_sent["options"]) == 2
    assert all(1 <= len(opt) <= 100 for opt in poll_sent["options"])
    assert poll_sent["is_anonymous"] is True
