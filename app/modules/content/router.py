"""HTTP routes for content automation: authenticated n8n bridge endpoints + panel UI endpoints."""
from typing import Annotated

from fastapi import APIRouter, Body, Depends, File, HTTPException, Request, UploadFile

from ...core import auth
from . import approval, bridge, crawler, db, media_slots

router = APIRouter(tags=["content"])
Viewer = Depends(auth.require("content"))
Editor = Depends(auth.require("content", "editor"))
Owner = Depends(auth.admin_user)


async def _require_n8n(request: Request) -> bytes:
    raw = await request.body()
    ok = bridge.verify_request(
        raw,
        secret_header=request.headers.get("X-Aiko-Secret"),
        signature_header=request.headers.get("X-Aiko-Signature"),
    )
    if not ok:
        raise HTTPException(401, "Invalid n8n bridge credentials")
    return raw


# ---------------------------------------------------------------- internal n8n bridge
@router.post("/internal/fetch")
async def internal_fetch(request: Request, _: bytes = Depends(_require_n8n)):
    body = await request.json()
    urls = body.get("urls") if isinstance(body, dict) else None
    if not isinstance(urls, list) or not urls:
        raise HTTPException(422, "urls must be a non-empty list")
    results = await crawler.fetch_iran_urls(urls)
    return {"ok": True, "count": len(results), "results": results}


@router.post("/internal/topics")
async def internal_topics(request: Request, _: bytes = Depends(_require_n8n)):
    body = await request.json()
    topics = body.get("topics") if isinstance(body, dict) else None
    if not isinstance(topics, list) or not topics:
        raise HTTPException(422, "topics must be a non-empty list")
    saved = db.save_topic_candidates(topics)
    sent, msg = await approval.send_topics_card(saved)
    return {"ok": True, "count": len(saved), "topics": saved, "telegram_sent": sent, "telegram_message": msg}


@router.post("/internal/review-request")
async def internal_review_request(request: Request, _: bytes = Depends(_require_n8n)):
    body = await request.json()
    if not isinstance(body, dict) or not body.get("pipeline_run_id") or not body.get("title"):
        raise HTTPException(422, "pipeline_run_id and title are required")
    payload = dict(body)
    if not payload.get("is_revision") or payload.get("images"):
        payload["images"] = media_slots.normalize_slots(
            payload.get("images"),
            title=str(payload.get("title") or ""),
            slug=str(payload.get("slug") or ""),
            focus_keyword=str(payload.get("focus_keyword") or ""),
        )
    article = db.upsert_review_request(payload)
    article = media_slots.ensure_article_slots(article["id"])
    sent, msg = await approval.send_approval_card(article)
    return {"ok": True, "article": article, "telegram_sent": sent, "telegram_message": msg}


@router.post("/internal/status-update")
async def internal_status_update(request: Request, _: bytes = Depends(_require_n8n)):
    body = await request.json()
    if not isinstance(body, dict) or not body.get("pipeline_run_id"):
        raise HTTPException(422, "pipeline_run_id is required")
    art = db.get_by_run_id(str(body["pipeline_run_id"]))
    if not art:
        art = db.upsert_review_request({
            "pipeline_run_id": body["pipeline_run_id"],
            "title": body.get("title") or body["pipeline_run_id"],
            "status": body.get("status") or "failed",
        })
    updated = db.record_decision(
        art["id"],
        str(body.get("status") or art["status"]),
        published_url=body.get("published_url"),
        feedback=str(body.get("feedback") or ""),
    )
    if body.get("status") == "published" and body.get("published_url"):
        await approval._broadcast_telegram(f"🎉 مقاله «{updated['title']}» با موفقیت در سایت منتشر شد:\n{body['published_url']}")
    elif body.get("status") == "failed" and body.get("feedback"):
        await approval._broadcast_telegram(f"⚠️ توقف کنترل کیفیت برای «{updated['title']}»:\n{body['feedback']}")
    return {"ok": True, "article": updated}


@router.get("/internal/articles")
async def internal_articles(_: bytes = Depends(_require_n8n), limit: int = 100):
    items = db.list_articles(limit=limit)
    return {
        "ok": True,
        "articles": [
            {
                "id": a["id"],
                "pipeline_run_id": a["pipeline_run_id"],
                "wp_post_id": a["wp_post_id"],
                "status": a["status"],
                "title": a["title"],
                "slug": a["slug"],
                "focus_keyword": a["focus_keyword"],
                "search_intent": a["search_intent"],
            }
            for a in items
        ],
    }


# ---------------------------------------------------------------- panel UI endpoints
@router.get("/articles")
def list_articles(status: str | None = None, limit: int = 50, _: dict = Viewer):
    items = db.list_articles(status=status, limit=limit)
    for idx, it in enumerate(items):
        if it.get("wp_post_id") and not (it.get("images") and isinstance(it["images"][0], dict) and it["images"][0].get("slot")):
            items[idx] = media_slots.ensure_article_slots(it["id"])
    return {
        "stats": db.stats(),
        "bridge": bridge.public_settings(),
        "items": items,
    }


@router.post("/articles/{article_id}/images/init")
def init_article_images(article_id: int, _: dict = Editor):
    art = media_slots.ensure_article_slots(article_id)
    return {"ok": True, "article": art}


@router.post("/articles/{article_id}/images/{slot_key}")
async def upload_article_slot_image(
    article_id: int,
    slot_key: str,
    file: Annotated[UploadFile, File(...)],
    _: dict = Editor,
):
    raw = await file.read()
    updated = await media_slots.upload_slot_image(article_id, slot_key, raw, file.filename or "upload.jpg")
    return {"ok": True, "article": updated}


@router.post("/articles/{article_id}/undo-revision")
async def undo_article_revision(article_id: int, _: dict = Owner):
    restored = await media_slots.restore_previous_revision(article_id)
    return {"ok": True, "article": restored}


@router.post("/articles/{article_id}/produce")
async def produce_article(article_id: int, user: dict = Editor):
    ok, msg = await approval.start_production(article_id, user=user)
    if not ok:
        raise HTTPException(502, msg)
    return {"ok": True, "message": msg, "article": db.get_article(article_id)}


@router.post("/custom")
async def create_custom_topic(body: Annotated[dict, Body()], user: dict = Editor):
    title = str(body.get("title") or "").strip()
    kw = str(body.get("focus_keyword") or title).strip()
    intent = str(body.get("search_intent") or "آموزشی / راهنمای انتخاب").strip()
    if len(title) < 3:
        raise HTTPException(422, "عنوان یا موضوع مقاله حداقل ۳ حرف باشد.")
    saved = db.save_topic_candidates([{"title": title, "focus_keyword": kw, "search_intent": intent}])
    ok, msg = await approval.start_production(saved[0]["id"], user=user)
    if not ok:
        raise HTTPException(502, msg)
    return {"ok": True, "message": msg, "article": db.get_article(saved[0]["id"])}


@router.post("/articles/{article_id}/decision")
async def decide_article(article_id: int, body: Annotated[dict, Body()], user: dict = Owner):
    decision = str(body.get("decision") or "").upper()
    feedback = str(body.get("feedback") or "")
    ok, msg = await approval.apply_decision(article_id, decision, user=user, feedback=feedback)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "article": db.get_article(article_id)}


@router.post("/trigger")
async def trigger_pipeline(body: Annotated[dict, Body()], user: dict = Editor):
    mode = str(body.get("mode") or "discover")
    ok, msg = await bridge.post_to_n8n(
        bridge.settings()["trigger_webhook"],
        {"mode": mode, "requested_by": user.get("name") or user.get("username")},
    )
    if not ok:
        raise HTTPException(502, msg)
    return {"ok": True, "message": msg}


@router.get("/settings")
def get_settings(_: dict = Owner):
    return bridge.public_settings()


@router.put("/settings")
def put_settings(body: Annotated[dict, Body()], _: dict = Owner):
    return bridge.save_settings(body)
