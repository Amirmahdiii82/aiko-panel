"""AI image slot prompts, WebP optimization, and direct WordPress draft placement."""
import asyncio
import base64
import html
import io
import json
import logging
import re

import httpx
from PIL import Image, ImageOps

from ...core import config as core_config
from ...core import integrations
from . import bridge, db

log = logging.getLogger("aiko.content.media_slots")

_TOPIC_EN_HINTS = [
    ("رژ لب مایع مات", "matte liquid lipstick routine and smooth velvety lips"),
    ("رژ لب", "luxury lipstick application and lip care"),
    ("لیپ پلامپر", "glossy lip plumper and hydrated fuller lips"),
    ("لیپ گلاس", "crystal clear lip gloss aesthetic makeup"),
    ("خط چشم", "precision eyeliner makeup artistry closeup"),
    ("سایه چشم", "eyeshadow blending palette beauty editorial"),
    ("ابرو", "feathered brow lamination and clear brow gel styling"),
    ("کانتور", "cream contour stick and bronzer sculpting makeup"),
    ("برنزر", "warm sunlit bronzer makeup glow"),
    ("رژگونه", "soft blush makeup on glowing skin"),
    ("کانسیلر", "hydrating under-eye concealer natural skin texture"),
    ("کرم پودر", "flawless foundation texture swatch and application"),
    ("ریمل", "volumizing mascara eyelashes macro beauty"),
    ("پوست خشک", "dewy hydrating skincare prep before makeup"),
    ("پوست چرب", "matte long-wear makeup prep for oily skin"),
]


class MediaSlotError(ValueError):
    """User-facing error during image optimization or WordPress placement."""


def _english_subject(title: str, slug: str, focus_keyword: str) -> str:
    joined = f"{title} {focus_keyword}"
    for fa_term, en_desc in _TOPIC_EN_HINTS:
        if fa_term in joined:
            return en_desc
    if slug:
        words = re.sub(r"[^a-z0-9]+", " ", slug.lower()).strip()
        if len(words) >= 4:
            return f"{words} beauty cosmetics editorial"
    return "luxury cosmetics makeup application tutorial"


def build_default_slots(*, title: str = "", slug: str = "", focus_keyword: str = "") -> list[dict]:
    """Generate 3 ready-to-use image slots (16:9 cover + 2 in-body 4:3 slots) when an article has none yet."""
    subj = _english_subject(title, slug, focus_keyword)
    kw_fa = (focus_keyword or title or "آرایش و زیبایی").strip()
    return [
        {
            "slot": "cover",
            "label_fa": "کاور اصلی مقاله (تصویر شاخص ۱۶:۹)",
            "aspect_ratio": "16:9",
            "ai_prompt": (
                f"Editorial luxury beauty photography of {subj}, soft diffused studio lighting, "
                "warm neutral beige and rose-gold cosmetic palette, ultra-clean minimalist composition, "
                "natural skin texture, photorealistic 8k, 16:9 widescreen aspect ratio, no text, no watermark, no brand logo"
            ),
            "pinterest_query": f"{subj.split(' and ')[0]} editorial beauty aesthetic",
            "alt_fa": (title or kw_fa)[:120],
            "uploaded": False,
        },
        {
            "slot": "slot_1",
            "label_fa": "تصویر اول داخل متن (آماده‌سازی و بافت محصول)",
            "aspect_ratio": "4:3",
            "ai_prompt": (
                f"Macro beauty close-up showing cosmetic texture and skin/lip preparation for {subj}, "
                "clean editorial studio lighting, soft pastel background, high detail, 4:3 aspect ratio, "
                "no text, no letters, no watermark"
            ),
            "pinterest_query": f"{subj.split(' and ')[0]} texture swatch closeup",
            "alt_fa": f"آماده‌سازی و نحوه استفاده از {kw_fa}"[:120],
            "uploaded": False,
        },
        {
            "slot": "slot_2",
            "label_fa": "تصویر دوم داخل متن (تکنیک اجرا و نتیجه نهایی)",
            "aspect_ratio": "4:3",
            "ai_prompt": (
                f"Close-up beauty tutorial photography demonstrating flawless final result of {subj}, "
                "natural healthy skin texture, soft warm daylight, luxury magazine aesthetic, 4:3 aspect ratio, "
                "no text, no watermark, no logo"
            ),
            "pinterest_query": f"{subj.split(' and ')[0]} makeup tutorial look",
            "alt_fa": f"نتیجه نهایی و تکنیک صحیح {kw_fa}"[:120],
            "uploaded": False,
        },
    ]


def normalize_slots(images: list | None, *, title: str = "", slug: str = "", focus_keyword: str = "") -> list[dict]:
    """Ensure `images` is a clean list of slot dicts (`cover`, `slot_1`, ...)."""
    items = [x for x in (images or []) if isinstance(x, dict)]
    if items and any(x.get("slot") and x.get("ai_prompt") for x in items):
        normalized = []
        for idx, it in enumerate(items):
            slot_key = str(it.get("slot") or ("cover" if idx == 0 else f"slot_{idx}")).strip()
            normalized.append({
                "slot": slot_key,
                "label_fa": str(it.get("label_fa") or ("کاور اصلی مقاله" if slot_key == "cover" else f"تصویر بخش {idx}")).strip(),
                "aspect_ratio": str(it.get("aspect_ratio") or ("16:9" if slot_key == "cover" else "4:3")).strip(),
                "ai_prompt": str(it.get("ai_prompt") or "").strip(),
                "pinterest_query": str(it.get("pinterest_query") or "").strip(),
                "alt_fa": str(it.get("alt_fa") or title or focus_keyword or "").strip(),
                "uploaded": bool(it.get("uploaded") or it.get("url") or it.get("media_id")),
                "media_id": it.get("media_id") or it.get("id"),
                "url": str(it.get("url") or "").strip(),
            })
        return normalized

    defaults = build_default_slots(title=title, slug=slug, focus_keyword=focus_keyword)
    # Preserve legacy uploaded cover if one existed before slot migration
    if items and (items[0].get("id") or items[0].get("url")):
        defaults[0]["uploaded"] = True
        defaults[0]["media_id"] = items[0].get("id") or items[0].get("media_id")
        defaults[0]["url"] = str(items[0].get("url") or "").strip()
        if items[0].get("alt"):
            defaults[0]["alt_fa"] = str(items[0]["alt"]).strip()
    return defaults


def ensure_article_slots(article_id: int) -> dict:
    """Return article with guaranteed `images` slots (persisting defaults if empty or legacy)."""
    art = db.get_article(article_id)
    if not art:
        raise MediaSlotError("مقاله پیدا نشد.")
    current = art.get("images") or []
    normalized = normalize_slots(
        current,
        title=art.get("title") or "",
        slug=art.get("slug") or "",
        focus_keyword=art.get("focus_keyword") or "",
    )
    if normalized != current:
        art = db.update_article_images(article_id, normalized) or art
    return art


def optimize_to_webp(raw_bytes: bytes, *, max_width: int = 1280) -> bytes:
    """Validate and convert an uploaded image (JPEG/PNG/WebP) into a clean, lightweight WebP."""
    if not raw_bytes or len(raw_bytes) < 64:
        raise MediaSlotError("فایل تصویر خالی یا نامعتبر است.")
    if len(raw_bytes) > 18 * 1024 * 1024:
        raise MediaSlotError("حجم فایل تصویر بیش از حد مجاز (۱۸ مگابایت) است.")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            if img.width > max_width or img.height > max_width:
                img.thumbnail((max_width, max_width), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=83, method=4)
            return out.getvalue()
    except MediaSlotError:
        raise
    except Exception as exc:
        raise MediaSlotError("فرمت فایل تصویر قابل پردازش نیست؛ لطفاً عکس JPG، PNG یا WebP بفرستید.") from exc


def build_gutenberg_figure(slot_key: str, *, media_id: int, image_url: str, alt_fa: str) -> str:
    safe_url = html.escape(image_url, quote=True)
    safe_alt = html.escape(alt_fa or "", quote=True)
    safe_slot = html.escape(slot_key, quote=True)
    return (
        f'<!-- wp:image {{"id":{int(media_id)},"sizeSlug":"large","linkDestination":"none","align":"center"}} -->\n'
        f'<figure class="wp-block-image aligncenter size-large" data-aiko-slot="{safe_slot}">'
        f'<img src="{safe_url}" alt="{safe_alt}" class="wp-image-{int(media_id)}"/></figure>\n'
        f'<!-- /wp:image -->'
    )


def inject_or_replace_slot_html(content_html: str, slot_key: str, *, media_id: int, image_url: str, alt_fa: str) -> str:
    """Place or replace an in-body Gutenberg image block at the exact slot position."""
    block = build_gutenberg_figure(slot_key, media_id=media_id, image_url=image_url, alt_fa=alt_fa)
    body = content_html or ""

    # 1) Replace existing uploaded Gutenberg block for this slot (idempotent replacement)
    existing_block_re = re.compile(
        rf'<!--\s*wp:image\b[^>]*-->\s*<figure\b[^>]*data-aiko-slot="{re.escape(slot_key)}"[^>]*>[\s\S]*?</figure>\s*<!--\s*/wp:image\s*-->',
        re.IGNORECASE,
    )
    if existing_block_re.search(body):
        return existing_block_re.sub(lambda _: block, body, count=1)

    existing_fig_re = re.compile(
        rf'<figure\b[^>]*data-aiko-slot="{re.escape(slot_key)}"[^>]*>[\s\S]*?</figure>',
        re.IGNORECASE,
    )
    if existing_fig_re.search(body):
        return existing_fig_re.sub(lambda _: block, body, count=1)

    # 2) Replace exact <!-- AIKO_IMAGE_SLOT_N --> comment emitted by n8n writer
    m_num = re.search(r"(\d+)$", slot_key)
    slot_num = int(m_num.group(1)) if m_num else 1
    marker_re = re.compile(rf"<!--\s*AIKO_IMAGE_SLOT_{slot_num}\s*-->", re.IGNORECASE)
    if marker_re.search(body):
        return marker_re.sub(lambda _: block, body, count=1)

    # 3) Fallback for legacy drafts without comment markers: insert cleanly before section heading N+1
    headings = list(re.finditer(r"<!--\s*wp:heading\b|<h2\b", body, re.IGNORECASE))
    if headings:
        # Dedup adjacent matches where <!-- wp:heading --> immediately precedes <h2>
        anchors: list[int] = []
        for h in headings:
            if not anchors or h.start() - anchors[-1] > 40:
                anchors.append(h.start())
        if len(anchors) >= 2:
            target_idx = min(slot_num, len(anchors) - 1)
            pos = anchors[target_idx]
            return body[:pos].rstrip() + "\n\n" + block + "\n\n" + body[pos:].lstrip()

    return (body.rstrip() + "\n\n" + block).strip()


def _iran_proxy() -> str | None:
    return (core_config.env("IRAN_PROXY_URL") or core_config.env("HTTP_PROXY_URL") or "").strip() or None


def _wp_rest_creds() -> tuple[str, str, str]:
    s = bridge.settings()
    wp_url = (s.get("wp_url") or "https://aikocosmetics.ir").strip().rstrip("/")
    return wp_url, (s.get("wp_app_user") or "").strip(), (s.get("wp_app_password") or "").strip()


async def wp_rest_request(
    method: str,
    endpoint: str,
    *,
    content: bytes | None = None,
    json_body: dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict | list:
    """Call WordPress REST API (/wp-json/wp/v2/...) via Application Password & IRAN_PROXY_URL."""
    wp_url, user, password = _wp_rest_creds()
    if not user or not password:
        raise MediaSlotError("نام کاربری یا رمز برنامه وردپرس (WP_APP_USER / WP_APP_PASSWORD) تنظیم نشده است.")
    url = f"{wp_url}/wp-json/wp/v2/{endpoint.lstrip('/')}"
    headers = {
        "Accept": "application/json",
        "User-Agent": integrations.UA,
    }
    if extra_headers:
        headers.update(extra_headers)
    proxy = _iran_proxy()
    last_exc: httpx.HTTPError | None = None
    r = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(45, connect=15),
                proxy=proxy,
                trust_env=False,
            ) as client:
                r = await client.request(
                    method,
                    url,
                    auth=(user, password),
                    headers=headers,
                    content=content,
                    json=json_body,
                )
            break
        except httpx.HTTPError as exc:
            last_exc = exc
            log.warning("WP REST request failed (%s %s, attempt %d/3): %s", method, endpoint, attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(0.8)
    if r is None:
        raise MediaSlotError(f"اتصال به وردپرس برقرار نشد ({last_exc.__class__.__name__}).") from last_exc
    if r.status_code not in (200, 201):
        detail = ""
        try:
            err = r.json()
            if isinstance(err, dict) and err.get("message"):
                detail = f": {err['message']}"
        except ValueError:
            pass
        raise MediaSlotError(f"خطای وردپرس (HTTP {r.status_code}){detail}")
    return r.json()


async def wp_mcp_call(tool_name: str, arguments: dict) -> dict:
    """Invoke a WordPress Easy MCP AI tool directly from Aiko Panel."""
    s = bridge.settings()
    token = s["wp_mcp_token"]
    url = s["wp_mcp_url"]
    if not token or not url:
        raise MediaSlotError("توکن اتصال وردپرس (Easy MCP) در تنظیمات مجله ثبت نشده است.")
    auth_header = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    headers = {
        "Authorization": auth_header,
        "Content-Type": "application/json",
        "User-Agent": integrations.UA,
    }
    iran_proxy = _iran_proxy()
    last_exc: httpx.HTTPError | None = None
    r = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(45, connect=15),
                proxy=iran_proxy,
                trust_env=False,
            ) as client:
                r = await client.post(url, json=rpc_payload, headers=headers)
            break
        except httpx.HTTPError as exc:
            last_exc = exc
            log.warning("WP MCP request failed (%s, attempt %d/3): %s", tool_name, attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(0.8)
    if r is None:
        raise MediaSlotError(f"اتصال به وردپرس برقرار نشد ({last_exc.__class__.__name__}).") from last_exc

    if r.status_code != 200:
        raise MediaSlotError(f"خطای وردپرس در اجرای {tool_name} (HTTP {r.status_code}).")
    data = r.json()
    if data.get("error"):
        msg = data["error"].get("message") if isinstance(data["error"], dict) else str(data["error"])
        raise MediaSlotError(f"خطای وردپرس: {msg}")
    res = data.get("result") or {}
    text = ((res.get("content") or [{}])[0]).get("text") or "{}"
    if res.get("isError"):
        raise MediaSlotError(f"خطای ابزار وردپرس: {text[:180]}")
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


async def upload_slot_image(article_id: int, slot_key: str, raw_bytes: bytes, filename: str = "image.jpg") -> dict:
    """Optimize an admin-provided image to WebP, upload to WordPress, and place into cover or body slot."""
    art = ensure_article_slots(article_id)
    wp_post_id = art.get("wp_post_id")
    if not wp_post_id:
        raise MediaSlotError("این موضوع هنوز پیش‌نویس وردپرس ندارد؛ ابتدا دکمه نگارش مقاله را بزنید.")

    slots = list(art.get("images") or [])
    target = next((s for s in slots if s.get("slot") == slot_key), None)
    if not target:
        raise MediaSlotError(f"جایگاه عکس «{slot_key}» در این مقاله وجود ندارد.")

    webp_bytes = optimize_to_webp(raw_bytes, max_width=1280 if slot_key == "cover" else 1200)
    slug = re.sub(r"[^a-z0-9-]+", "-", (art.get("slug") or f"post-{wp_post_id}").lower()).strip("-") or f"post-{wp_post_id}"
    wp_filename = f"{slug}-{slot_key}.webp"
    img_title = target.get("label_fa") or art.get("title") or wp_filename
    img_alt = target.get("alt_fa") or art.get("title") or ""

    _, wp_user, wp_pass = _wp_rest_creds()
    use_rest = bool(wp_user and wp_pass)

    if use_rest:
        media_obj = await wp_rest_request(
            "POST",
            "media",
            content=webp_bytes,
            extra_headers={
                "Content-Type": "image/webp",
                "Content-Disposition": f'attachment; filename="{wp_filename}"',
            },
        )
        media_id = media_obj.get("id") if isinstance(media_obj, dict) else None
        source_url = (
            (media_obj.get("source_url") if isinstance(media_obj, dict) else "")
            or ((media_obj.get("guid") or {}).get("rendered") if isinstance(media_obj, dict) else "")
            or ""
        )
        if not media_id:
            raise MediaSlotError("آپلود عکس در رسانه وردپرس انجام نشد.")
        try:
            await wp_rest_request("POST", f"media/{int(media_id)}", json_body={"title": img_title, "alt_text": img_alt})
        except MediaSlotError as exc:
            log.warning("Could not update media alt/title for #%s: %s", media_id, exc)

        if slot_key == "cover":
            await wp_rest_request("POST", f"posts/{int(wp_post_id)}", json_body={"featured_media": int(media_id)})
        else:
            post_obj = await wp_rest_request("GET", f"posts/{int(wp_post_id)}?context=edit")
            cur_html = (
                ((post_obj.get("content") or {}).get("raw") if isinstance(post_obj, dict) else "")
                or ((post_obj.get("content") or {}).get("rendered") if isinstance(post_obj, dict) else "")
                or ""
            )
            if not cur_html:
                raise MediaSlotError("خواندن متن پیش‌نویس از وردپرس ناموفق بود.")
            updated_html = inject_or_replace_slot_html(
                cur_html,
                slot_key,
                media_id=int(media_id),
                image_url=source_url,
                alt_fa=img_alt,
            )
            await wp_rest_request("POST", f"posts/{int(wp_post_id)}", json_body={"content": updated_html})
    else:
        uploaded = await wp_mcp_call(
            "wp_upload_media",
            {
                "filename": wp_filename,
                "content_base64": base64.b64encode(webp_bytes).decode("ascii"),
                "title": img_title,
                "alt_text": img_alt,
            },
        )
        media_obj = uploaded.get("media") if isinstance(uploaded.get("media"), dict) else uploaded
        media_id = media_obj.get("id") or media_obj.get("media_id")
        source_url = (
            media_obj.get("source_url")
            or media_obj.get("url")
            or (media_obj.get("guid") or {}).get("rendered")
            or ""
        )
        if not media_id:
            raise MediaSlotError("آپلود عکس در رسانه وردپرس انجام نشد.")

        if slot_key == "cover":
            await wp_mcp_call("wp_update_post", {"post_id": int(wp_post_id), "featured_media": int(media_id)})
        else:
            full = await wp_mcp_call("wp_get_post_full", {"id": int(wp_post_id), "context": "edit"})
            post_obj = full.get("post") if isinstance(full.get("post"), dict) else full
            cur_html = (
                (post_obj.get("content") or {}).get("raw")
                or (post_obj.get("content") or {}).get("rendered")
                or ""
            )
            if not cur_html:
                raise MediaSlotError("خواندن متن پیش‌نویس از وردپرس ناموفق بود.")
            if not source_url:
                m_info = await wp_mcp_call("wp_get_media", {"media_id": int(media_id)})
                m_inner = m_info.get("media") if isinstance(m_info.get("media"), dict) else m_info
                source_url = m_inner.get("source_url") or m_inner.get("url") or ""
            updated_html = inject_or_replace_slot_html(
                cur_html,
                slot_key,
                media_id=int(media_id),
                image_url=source_url,
                alt_fa=img_alt,
            )
            await wp_mcp_call("wp_update_post", {"post_id": int(wp_post_id), "content": updated_html})

    target["uploaded"] = True
    target["media_id"] = int(media_id)
    if source_url:
        target["url"] = source_url
    return db.update_article_images(article_id, slots) or art


async def restore_previous_revision(article_id: int) -> dict:
    """1-click safety net: restore the most recent clean WordPress revision for an article."""
    art = db.get_article(article_id)
    if not art or not art.get("wp_post_id"):
        raise MediaSlotError("پیش‌نویس وردپرس برای این مقاله ثبت نشده است.")
    wp_post_id = int(art["wp_post_id"])
    rev_res = await wp_mcp_call("wp_list_revisions", {"post_id": wp_post_id, "per_page": 10})
    revisions = rev_res.get("revisions") if isinstance(rev_res.get("revisions"), list) else (rev_res if isinstance(rev_res, list) else [])
    if len(revisions) < 1:
        raise MediaSlotError("نسخه ذخیره‌شده قبلی در تاریخچه وردپرس یافت نشد.")

    # Pick the first previous revision (index 1 if >=2 revisions exist and index 0 matches current, else index 0)
    chosen = None
    for idx, r in enumerate(revisions):
        r_title = str((r.get("title") or {}).get("raw") or (r.get("title") or {}).get("rendered") or r.get("title") or "").strip()
        if idx == 0 and len(revisions) > 1 and r_title == art.get("title"):
            continue
        if r_title and r_title != "بدون عنوان":
            chosen = r
            break
    if not chosen:
        chosen = revisions[-1]

    rev_id = int(chosen["id"])
    await wp_mcp_call("wp_restore_revision", {"revision_id": rev_id})
    full = await wp_mcp_call("wp_get_post_full", {"id": wp_post_id, "context": "edit"})
    post = full.get("post") if isinstance(full.get("post"), dict) else full
    meta = post.get("meta") or {}
    restored_title = str((post.get("title") or {}).get("raw") or (post.get("title") or {}).get("rendered") or art["title"]).strip()
    return db.upsert_review_request({
        "pipeline_run_id": art["pipeline_run_id"],
        "wp_post_id": wp_post_id,
        "status": "pending_approval",
        "title": restored_title,
        "seo_title": str(meta.get("rank_math_title") or restored_title),
        "meta_description": str(meta.get("rank_math_description") or art.get("meta_description") or ""),
        "slug": str(post.get("slug") or art.get("slug") or ""),
        "preview_url": f"https://aikocosmetics.ir/?p={wp_post_id}&preview=true",
        "qc_status": art.get("qc_status") or "PASS",
    })
