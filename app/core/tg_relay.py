"""Resilient internal Telegram relay (/tg-relay/{method}) for n8n channel publishing.

Prevents Telegram 400 Bad Request failures and infinite n8n retry loops by:
* Normalizing and percent-encoding Persian/Unicode WordPress URLs and downloading images with browser User-Agent.
* Validating downloaded bytes with Pillow (rejecting HTML botguard pages) and transcoding WebP/PNG/RGBA/oversized
  images to standard RGB JPEG within Telegram's dimension and aspect-ratio rules.
* Repairing, tag-balancing, entity-decoding, and visible-length-truncating Telegram HTML captions/texts.
* Sanitizing inline keyboard button labels/URLs and sendPoll questions/options.
* Degrading gracefully when photos 404/botguard (album -> single photo -> text), when a poll being replied to was
  deleted in the channel, when entities or buttons still fail, or when @Aiko_Cosmetics needs numeric chat_id.
"""
import html
import io
import json
import os
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from . import integrations

AIKO_CHANNEL_USERNAME = "@aiko_cosmetics"
AIKO_CHANNEL_NUMERIC_ID = "-1003992924073"
TG_BOT_PROXY_BASE = "http://caddy:8081/tg-bot"

_FA_AR_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_ALLOWED_TAGS = {"b", "i", "u", "s", "tg-spoiler", "code", "pre", "blockquote", "a"}
_TAG_ALIASES = {
    "strong": "b",
    "em": "i",
    "spoiler": "tg-spoiler",
    "del": "s",
    "strike": "s",
    "ins": "u",
}
_TRUNCATED_TAIL_TAG_RE = re.compile(r"(?:\s*🔗\s*)?<[a-zA-Z/][^>]*$")
_FA_NUMERIC_ENTITY_RE = re.compile(r"&#([۰-۹٠-٩]+);")
_TOKEN_RE = re.compile(r"(<[^>]+>)")
_TAG_PARSE_RE = re.compile(r"^<\s*(/)?\s*([a-zA-Z0-9-]+)([^>]*)>$", re.DOTALL)
_HREF_RE = re.compile(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)


class PhotoUnavailableError(Exception):
    def __init__(self, message: str, *, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _slice_utf16(text: str, max_units: int) -> tuple[str, bool]:
    if max_units <= 0:
        return "", bool(text)
    if _utf16_len(text) <= max_units:
        return text, False
    acc: list[str] = []
    used = 0
    for ch in text:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > max_units:
            break
        acc.append(ch)
        used += w
    return "".join(acc), True


def _repair_fa_entities(text: str) -> str:
    return _FA_NUMERIC_ENTITY_RE.sub(lambda m: f"&#{m.group(1).translate(_FA_AR_DIGITS)};", text)


def normalize_http_url(raw: Any) -> str:
    """Return a clean, ASCII-encoded http(s) URL accepted by Telegram and httpx, or '' if invalid."""
    s = html.unescape(str(raw or "")).strip()
    if not s:
        return ""
    s = s.translate(_FA_AR_DIGITS)
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return ""
    host_port = parts.netloc.strip()
    userinfo, at, hostpart = host_port.rpartition("@")
    host, colon, port = hostpart.partition(":")
    if "." not in host:
        return ""
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    netloc = (f"{userinfo}@" if at else "") + ascii_host + (f":{port}" if colon else "")
    path = quote(unquote(parts.path or "/"), safe="/:@!$&'()*+,;=-._~")
    query = quote(unquote(parts.query), safe="/?:@!$&'()*+,;=-._~")
    fragment = quote(unquote(parts.fragment), safe="/?:@!$&'()*+,;=-._~")
    return urlunsplit((scheme, netloc, path, query, fragment))


def sanitize_telegram_html(raw: Any, max_visible: int = 1020) -> str:
    """Produce strictly balanced, entity-safe Telegram HTML within Telegram's visible UTF-16 limit."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = _TRUNCATED_TAIL_TAG_RE.sub("", s)
    s = _repair_fa_entities(s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)

    out: list[str] = []
    stack: list[str] = []
    visible_used = 0
    truncated = False

    for token in _TOKEN_RE.split(s):
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            m = _TAG_PARSE_RE.match(token)
            if not m:
                continue
            is_close = bool(m.group(1))
            tag_raw = m.group(2).lower()
            attrs = m.group(3) or ""
            if tag_raw == "br":
                if not is_close and visible_used < max_visible:
                    out.append("\n")
                    visible_used += 1
                continue
            if tag_raw in ("p", "div"):
                if is_close and visible_used < max_visible:
                    out.append("\n")
                    visible_used += 1
                continue

            tag = _TAG_ALIASES.get(tag_raw, tag_raw)
            if tag not in _ALLOWED_TAGS:
                continue

            if not is_close:
                if tag == "a":
                    hm = _HREF_RE.search(attrs)
                    href_raw = (hm.group(1) or hm.group(2) or hm.group(3) or "") if hm else ""
                    clean_url = normalize_http_url(href_raw)
                    if not clean_url:
                        continue
                    safe_attr = clean_url.replace("&", "&amp;").replace('"', "%22")
                    out.append(f'<a href="{safe_attr}">')
                    stack.append("a")
                else:
                    out.append(f"<{tag}>")
                    stack.append(tag)
            elif tag in stack:
                while stack:
                    top = stack.pop()
                    out.append(f"</{top}>")
                    if top == tag:
                        break
            continue

        # Text node
        plain = html.unescape(_repair_fa_entities(token))
        if not plain:
            continue
        remaining = max_visible - visible_used
        if remaining <= 0:
            truncated = True
            break
        chunk, was_cut = _slice_utf16(plain, remaining - 1 if _utf16_len(plain) > remaining else remaining)
        escaped = chunk.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        out.append(escaped)
        visible_used += _utf16_len(chunk)
        if was_cut:
            out.append("…")
            truncated = True
            break

    while stack:
        out.append(f"</{stack.pop()}>")

    joined = "".join(out)
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
    if truncated and not joined.endswith("…") and "</" not in joined[-20:]:
        joined = joined.rstrip() + "…"
    return joined


def strip_html_plain(raw: Any, max_visible: int = 1020) -> str:
    """Convert HTML string into clean plain text within max_visible UTF-16 code units."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = _TRUNCATED_TAIL_TAG_RE.sub("", s)
    s = re.sub(r"<\s*br\s*/?\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</\s*(?:p|div)\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(_repair_fa_entities(s))
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    chunk, was_cut = _slice_utf16(s, max_visible - 1 if _utf16_len(s) > max_visible else max_visible)
    return (chunk.rstrip() + "…") if was_cut else chunk


def sanitize_reply_markup(markup: Any, *, allow_inline: bool = True) -> dict | None:
    if not allow_inline or not isinstance(markup, dict):
        return None
    kb = markup.get("inline_keyboard")
    if not isinstance(kb, list):
        return markup if markup else None
    clean_rows: list[list[dict]] = []
    for row in kb:
        if not isinstance(row, list):
            continue
        clean_row: list[dict] = []
        for btn in row:
            if not isinstance(btn, dict):
                continue
            label = strip_html_plain(btn.get("text") or "", 60).replace("\n", " ").strip()
            if "url" in btn:
                clean_url = normalize_http_url(btn.get("url"))
                if not clean_url:
                    continue
                clean_row.append({"text": label or "🛍 مشاهده در سایت آیکو", "url": clean_url})
            elif "callback_data" in btn:
                cb = str(btn.get("callback_data") or "").strip()
                if not cb or len(cb.encode("utf-8")) > 64:
                    continue
                if not label:
                    continue
                clean_row.append({"text": label, "callback_data": cb})
        if clean_row:
            clean_rows.append(clean_row)
    return {"inline_keyboard": clean_rows} if clean_rows else None


def canonical_media_url(url: str) -> str:
    replaced = re.sub(
        r"^https?://aiko\.infinitcode\.ir/wp-uploads/",
        "https://aikocosmetics.ir/wp-content/uploads/",
        str(url or "").strip(),
        flags=re.IGNORECASE,
    )
    return normalize_http_url(replaced)


def _transcode_photo_to_jpeg(raw_bytes: bytes) -> tuple[str, bytes, str]:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as src:
            src.load()
            img = ImageOps.exif_transpose(src)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PhotoUnavailableError(f"downloaded content is not a valid image ({exc})", permanent=True) from exc

    w, h = img.size
    if w <= 0 or h <= 0:
        raise PhotoUnavailableError("image has zero dimensions", permanent=True)

    # Flatten alpha / palette transparency onto pure white RGB canvas
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # Scale down oversized dimensions (Telegram requires w+h <= 10000; <= 2048 uploads fast and sharp)
    max_side = max(img.size)
    if max_side > 2048:
        scale = 2048 / max_side
        new_size = (max(1, round(img.size[0] * scale)), max(1, round(img.size[1] * scale)))
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    # Pad extreme aspect ratios (> 18:1) so Telegram never rejects with PHOTO_INVALID_DIMENSIONS (limit 20:1)
    w, h = img.size
    if max(w, h) / max(1, min(w, h)) > 18:
        if w >= h:
            target_h = max(1, -(-w // 18))
            padded = Image.new("RGB", (w, target_h), (255, 255, 255))
            padded.paste(img, (0, (target_h - h) // 2))
        else:
            target_w = max(1, -(-h // 18))
            padded = Image.new("RGB", (target_w, h), (255, 255, 255))
            padded.paste(img, ((target_w - w) // 2, 0))
        img = padded

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    jpg = buf.getvalue()
    if len(jpg) > 9_000_000:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=72, optimize=True)
        jpg = buf.getvalue()
    return "photo.jpg", jpg, "image/jpeg"


async def fetch_and_normalize_photo(url: str) -> tuple[str, bytes, str]:
    real_url = canonical_media_url(url)
    if not real_url:
        raise PhotoUnavailableError(f"invalid image URL: {url!r}", permanent=True)

    env_proxy = (os.environ.get("IRAN_PROXY_URL") or "").strip() or None
    is_iran_host = "aikocosmetics.ir" in real_url or "aiko.infinitcode.ir" in real_url
    proxies_to_try: list[str | None] = [env_proxy, None] if (is_iran_host and env_proxy) else [None]
    req_headers = {
        "User-Agent": integrations.UA,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }

    last_err: Exception | None = None
    for px in proxies_to_try:
        try:
            async with httpx.AsyncClient(
                proxy=px,
                trust_env=False,
                follow_redirects=True,
                timeout=25,
                headers=req_headers,
            ) as dl:
                r = await dl.get(real_url)
            if r.status_code in (404, 410):
                raise PhotoUnavailableError(f"image not found ({r.status_code}) for {real_url}", permanent=True)
            if r.status_code != 200 or not r.content:
                last_err = PhotoUnavailableError(f"image download failed ({r.status_code}) for {real_url}", permanent=False)
                continue
            return _transcode_photo_to_jpeg(r.content)
        except PhotoUnavailableError as exc:
            if exc.permanent:
                raise
            last_err = exc
        except httpx.HTTPError as exc:
            last_err = PhotoUnavailableError(f"image connection error ({exc.__class__.__name__}) for {real_url}", permanent=False)

    if isinstance(last_err, PhotoUnavailableError):
        raise last_err
    raise PhotoUnavailableError(f"image download failed for {real_url}", permanent=False)


def _tg_error_description(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("description") or "")
    except ValueError:
        pass
    return resp.text[:300]


def _is_channel_chat(chat_id: Any) -> bool:
    s = str(chat_id or "").strip().lower()
    return s.startswith("@") or s.startswith("-100")


async def _post_to_tg_with_auto_heal(
    tg: httpx.AsyncClient,
    method: str,
    headers: dict[str, str],
    *,
    json_body: dict | None = None,
    form_data: dict | None = None,
    files: dict | None = None,
) -> httpx.Response:
    """Send a single Telegram method and automatically heal recoverable 400 Bad Request responses."""
    tg_url = f"{TG_BOT_PROXY_BASE}/{method}"

    async def _send(jb: dict | None, fd: dict | None) -> httpx.Response:
        if files:
            return await tg.post(tg_url, headers=headers, data=fd, files=files)
        return await tg.post(tg_url, headers=headers, json=jb)

    cur_json = dict(json_body) if json_body is not None else None
    cur_form = dict(form_data) if form_data is not None else None
    resp = await _send(cur_json, cur_form)

    for _ in range(3):
        if resp.status_code != 400:
            break
        desc = _tg_error_description(resp).lower()
        payload = cur_form if files else cur_json
        if payload is None:
            break

        # 1) Deleted poll / target message on reply_parameters -> mark skipped cleanly without orphan channel message
        has_reply = "reply_parameters" in payload or "reply_to_message_id" in payload
        if has_reply and ("message to be replied not found" in desc or "reply_message_not_found" in desc):
            skip_body = json.dumps(
                {"ok": True, "skipped": "reply_target_deleted", "result": {"message_id": 0}},
                ensure_ascii=False,
            ).encode("utf-8")
            return httpx.Response(200, content=skip_body, headers={"content-type": "application/json"})

        # 2) @Aiko_Cosmetics username resolution failure -> retry with numeric channel id
        chat_val = str(payload.get("chat_id") or "").strip()
        if "chat not found" in desc and chat_val.lower() == AIKO_CHANNEL_USERNAME:
            payload["chat_id"] = AIKO_CHANNEL_NUMERIC_ID
            resp = await _send(cur_json, cur_form)
            continue

        # 3) Entity parsing rejection -> strip HTML tags to plain text and drop parse_mode
        if ("can't parse entities" in desc or "entity_bounds" in desc) and (
            "parse_mode" in payload or (method == "sendMediaGroup" and "media" in payload)
        ):
            if method == "sendMediaGroup" and "media" in payload:
                media_list = json.loads(payload["media"]) if isinstance(payload["media"], str) else list(payload["media"])
                changed = False
                for item in media_list:
                    if isinstance(item, dict) and "parse_mode" in item:
                        item.pop("parse_mode", None)
                        if "caption" in item:
                            item["caption"] = strip_html_plain(item["caption"], 1020)
                        changed = True
                if not changed:
                    break
                payload["media"] = json.dumps(media_list, ensure_ascii=False) if isinstance(payload["media"], str) else media_list
            else:
                payload.pop("parse_mode", None)
                if "text" in payload:
                    payload["text"] = strip_html_plain(payload["text"], 4050)
                if "caption" in payload:
                    payload["caption"] = strip_html_plain(payload["caption"], 1020)
            resp = await _send(cur_json, cur_form)
            continue

        # 4) Inline keyboard / button rejection -> drop reply_markup and retry
        if "reply_markup" in payload and (
            "button_url_invalid" in desc or "inline keyboard" in desc or "reply_markup" in desc or "button" in desc
        ):
            payload.pop("reply_markup", None)
            resp = await _send(cur_json, cur_form)
            continue

        break

    return resp


def _build_multipart_fields(body: dict, *, skip_keys: set[str]) -> dict[str, str]:
    data: dict[str, str] = {}
    for k, v in body.items():
        if k in skip_keys or v is None:
            continue
        if isinstance(v, (dict, list)):
            data[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, bool):
            data[k] = "true" if v else "false"
        else:
            data[k] = str(v)
    return data


async def _send_text_fallback(
    tg: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    chat_id: Any,
    caption: str,
    parse_mode: str | None,
    reply_markup: dict | None,
) -> httpx.Response:
    msg_body: dict[str, Any] = {
        "chat_id": chat_id,
        "text": sanitize_telegram_html(caption, 4050) if parse_mode == "HTML" else strip_html_plain(caption, 4050),
        "disable_web_page_preview": False,
    }
    if parse_mode == "HTML":
        msg_body["parse_mode"] = "HTML"
    if reply_markup:
        msg_body["reply_markup"] = reply_markup
    return await _post_to_tg_with_auto_heal(tg, "sendMessage", headers, json_body=msg_body)


async def relay_telegram_call(method: str, body: dict, secret: str) -> tuple[bytes, int, str]:
    """Normalize payload, upload media as clean RGB JPEG, and execute with multi-layer 400 protection."""
    body = dict(body or {})
    headers = {"X-Aiko-Secret": secret}

    # Pre-sanitize common fields across methods
    is_html = str(body.get("parse_mode") or "").upper() == "HTML"
    if "reply_markup" in body:
        clean_rm = sanitize_reply_markup(body.get("reply_markup"), allow_inline=(method != "sendMediaGroup"))
        if clean_rm:
            body["reply_markup"] = clean_rm
        else:
            body.pop("reply_markup", None)

    if "caption" in body and body["caption"] is not None:
        body["caption"] = sanitize_telegram_html(body["caption"], 1020) if is_html else strip_html_plain(body["caption"], 1020)
        if not is_html:
            body.pop("parse_mode", None)

    if method == "sendMessage":
        raw_txt = body.get("text") or ""
        body["text"] = sanitize_telegram_html(raw_txt, 4050) if is_html else strip_html_plain(raw_txt, 4050)
        if not body["text"]:
            body["text"] = "✨ @Aiko_Cosmetics"
        if not is_html:
            body.pop("parse_mode", None)

    elif method == "sendPoll":
        body.pop("parse_mode", None)
        q = strip_html_plain(body.get("question") or "", 295).replace("\n", " ").strip()
        body["question"] = q or "کدام انتخاب بیشتر به استایل تو می‌خورد؟"
        raw_opts = body.get("options") if isinstance(body.get("options"), list) else []
        clean_opts: list[str] = []
        seen_opts: set[str] = set()
        for opt in raw_opts:
            txt = opt.get("text", "") if isinstance(opt, dict) else str(opt or "")
            cleaned = strip_html_plain(txt, 98).replace("\n", " ").strip()
            key = cleaned.lower()
            if cleaned and key not in seen_opts:
                seen_opts.add(key)
                clean_opts.append(cleaned)
            if len(clean_opts) >= 10:
                break
        if len(clean_opts) < 2:
            for fallback_opt in ("گزینه اول", "گزینه دوم"):
                if fallback_opt not in seen_opts:
                    clean_opts.append(fallback_opt)
                if len(clean_opts) >= 2:
                    break
        body["options"] = clean_opts
        if _is_channel_chat(body.get("chat_id")):
            body["is_anonymous"] = True

    async with httpx.AsyncClient(trust_env=False, timeout=45) as tg:
        if method == "sendPhoto" and isinstance(body.get("photo"), str) and body["photo"].startswith("http"):
            caption = str(body.get("caption") or "").strip()
            pm = "HTML" if is_html else None
            rm = body.get("reply_markup")
            try:
                fname, content, ct = await fetch_and_normalize_photo(body["photo"])
            except PhotoUnavailableError as exc:
                if exc.permanent and caption:
                    resp = await _send_text_fallback(
                        tg, headers, chat_id=body.get("chat_id"), caption=caption, parse_mode=pm, reply_markup=rm
                    )
                    return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")
                err = json.dumps({"ok": False, "error_code": 502, "description": str(exc)}).encode("utf-8")
                return err, 502, "application/json"

            form = _build_multipart_fields(body, skip_keys={"photo"})
            resp = await _post_to_tg_with_auto_heal(tg, "sendPhoto", headers, form_data=form, files={"photo": (fname, content, ct)})
            if resp.status_code == 400 and caption:
                desc = _tg_error_description(resp).lower()
                if any(k in desc for k in ("image_process_failed", "photo_", "wrong file", "failed to get http url")):
                    resp = await _send_text_fallback(
                        tg, headers, chat_id=body.get("chat_id"), caption=caption, parse_mode=pm, reply_markup=rm
                    )
            return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")

        if method == "sendMediaGroup" and isinstance(body.get("media"), list):
            raw_items = [dict(it) for it in body["media"] if isinstance(it, dict)]
            # Preserve the first non-empty caption across skipped/deduplicated album items
            group_caption = ""
            group_is_html = False
            for it in raw_items:
                if it.get("caption"):
                    group_is_html = str(it.get("parse_mode") or "").upper() == "HTML"
                    group_caption = (
                        sanitize_telegram_html(it["caption"], 1020)
                        if group_is_html
                        else strip_html_plain(it["caption"], 1020)
                    )
                    break

            files: dict[str, tuple[str, bytes, str]] = {}
            valid_items: list[dict[str, Any]] = []
            seen_urls: set[str] = set()
            transient_err: PhotoUnavailableError | None = None

            for idx, item in enumerate(raw_items):
                m = item.get("media")
                item_clean = {k: v for k, v in item.items() if k not in ("caption", "parse_mode")}
                if isinstance(m, str) and m.startswith("http"):
                    canon = canonical_media_url(m)
                    if not canon or canon in seen_urls:
                        continue
                    try:
                        fname, content, ct = await fetch_and_normalize_photo(canon)
                    except PhotoUnavailableError as exc:
                        if not exc.permanent:
                            transient_err = exc
                        continue
                    seen_urls.add(canon)
                    attach_key = f"photo{idx}"
                    files[attach_key] = (f"{attach_key}.jpg", content, ct)
                    item_clean["media"] = f"attach://{attach_key}"
                    valid_items.append(item_clean)
                elif m:
                    valid_items.append(item_clean)

            if len(valid_items) >= 2:
                if group_caption:
                    valid_items[0]["caption"] = group_caption
                    if group_is_html:
                        valid_items[0]["parse_mode"] = "HTML"
                form = {"chat_id": str(body.get("chat_id") or ""), "media": json.dumps(valid_items, ensure_ascii=False)}
                resp = await _post_to_tg_with_auto_heal(
                    tg, "sendMediaGroup", headers, form_data=form if files else None,
                    json_body=None if files else {"chat_id": body.get("chat_id"), "media": valid_items},
                    files=files or None,
                )
                return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")

            if len(valid_items) == 1:
                only = valid_items[0]
                single_form: dict[str, str] = {"chat_id": str(body.get("chat_id") or "")}
                if group_caption:
                    single_form["caption"] = group_caption
                    if group_is_html:
                        single_form["parse_mode"] = "HTML"
                media_ref = str(only.get("media") or "")
                if media_ref.startswith("attach://"):
                    key = media_ref.removeprefix("attach://")
                    resp = await _post_to_tg_with_auto_heal(
                        tg, "sendPhoto", headers, form_data=single_form, files={"photo": files[key]}
                    )
                else:
                    single_json: dict[str, Any] = {**single_form, "photo": media_ref}
                    resp = await _post_to_tg_with_auto_heal(tg, "sendPhoto", headers, json_body=single_json)
                return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")

            if transient_err is not None:
                err = json.dumps({"ok": False, "error_code": 502, "description": str(transient_err)}).encode("utf-8")
                return err, 502, "application/json"

            if group_caption:
                resp = await _send_text_fallback(
                    tg,
                    headers,
                    chat_id=body.get("chat_id"),
                    caption=group_caption,
                    parse_mode="HTML" if group_is_html else None,
                    reply_markup=None,
                )
                return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")

        resp = await _post_to_tg_with_auto_heal(tg, method, headers, json_body=body)
        return resp.content, resp.status_code, resp.headers.get("content-type", "application/json")
