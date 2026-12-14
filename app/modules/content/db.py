"""Content automation storage (`data/content.db`)."""
import hashlib
import json
import re
from pathlib import Path

from ...core import db as core_db

database = core_db.Database("content", migrations=Path(__file__).resolve().parent / "migrations")


def get_article(article_id: int) -> dict | None:
    with database.read() as con:
        row = core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (article_id,)))
    return _hydrate(row) if row else None


def get_by_run_id(run_id: str) -> dict | None:
    with database.read() as con:
        row = core_db.one(con.execute("SELECT * FROM articles WHERE pipeline_run_id = ?", (run_id,)))
    return _hydrate(row) if row else None


def list_articles(*, status: str | None = None, limit: int = 50) -> list[dict]:
    sql = "SELECT * FROM articles"
    params: list = []
    if status:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(limit, 200)))
    with database.read() as con:
        rows = core_db.rows(con.execute(sql, params))
    return [_hydrate(r) for r in rows]


def save_topic_candidates(topics: list[dict]) -> list[dict]:
    """Save discovered topic candidates as `pending_topic` rows (idempotent by keyword/title hash)."""
    now = core_db.now()
    saved = []
    with database.tx() as con:
        for t in topics[:10]:
            title = str(t.get("title") or "").strip()
            if not title:
                continue
            kw = str(t.get("focus_keyword") or title).strip()
            slug = re.sub(r"[^a-z0-9-]+", "-", str(t.get("slug") or "").lower()).strip("-")
            digest = hashlib.sha1(f"{title}|{kw}".encode()).hexdigest()[:10]
            run_id = str(t.get("pipeline_run_id") or f"topic-{digest}")
            existing = core_db.one(con.execute("SELECT id FROM articles WHERE pipeline_run_id = ?", (run_id,)))
            if existing:
                art_id = existing["id"]
            else:
                cur = con.execute(
                    """INSERT INTO articles (
                       pipeline_run_id, status, title, slug, focus_keyword, secondary_keywords,
                       search_intent, category, feedback, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id,
                        "pending_topic",
                        title,
                        slug,
                        kw,
                        _dumps(t.get("secondary_keywords"), []),
                        str(t.get("search_intent") or "").strip(),
                        str(t.get("category") or "").strip(),
                        str(t.get("angle") or "").strip(),
                        now,
                        now,
                    ),
                )
                art_id = cur.lastrowid
            saved.append(_hydrate(core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (art_id,)))))
    return saved


def upsert_review_request(payload: dict) -> dict:
    """Idempotently create or update an article awaiting human approval."""
    now = core_db.now()
    run_id = str(payload["pipeline_run_id"]).strip()
    fields = {
        "wp_post_id": payload.get("wp_post_id"),
        "status": str(payload.get("status") or "pending_approval"),
        "title": str(payload.get("title") or "").strip(),
        "seo_title": str(payload.get("seo_title") or "").strip(),
        "meta_description": str(payload.get("meta_description") or "").strip(),
        "slug": str(payload.get("slug") or "").strip(),
        "focus_keyword": str(payload.get("focus_keyword") or "").strip(),
        "secondary_keywords": _dumps(payload.get("secondary_keywords"), []),
        "search_intent": str(payload.get("search_intent") or "").strip(),
        "category": str(payload.get("category") or "").strip(),
        "preview_url": str(payload.get("preview_url") or "").strip(),
        "products_json": _dumps(payload.get("products"), []),
        "images_json": _dumps(payload.get("images"), []),
        "sources_json": _dumps(payload.get("sources"), []),
        "qc_report_json": _dumps(payload.get("qc_report"), {}),
        "qc_status": str(payload.get("qc_status") or "").strip().upper(),
        "cost_usd": float(payload.get("cost_usd") or 0),
    }
    with database.tx() as con:
        existing = core_db.one(con.execute("SELECT * FROM articles WHERE pipeline_run_id = ?", (run_id,)))
        if existing:
            rev = existing["revision_count"] + (1 if payload.get("is_revision") else 0)
            prev_cost = float(existing["cost_usd"] or 0)
            total_cost = round(prev_cost + fields["cost_usd"], 6) if payload.get("is_revision") else fields["cost_usd"]
            safe_title = fields["title"] if (fields["title"] and fields["title"] != "بدون عنوان") else existing["title"]
            con.execute(
                """UPDATE articles SET
                   wp_post_id=COALESCE(?, wp_post_id), status=?, title=?,
                   seo_title=COALESCE(NULLIF(?, ''), seo_title),
                   meta_description=COALESCE(NULLIF(?, ''), meta_description),
                   slug=COALESCE(NULLIF(?, ''), slug),
                   focus_keyword=COALESCE(NULLIF(?, ''), focus_keyword),
                   secondary_keywords=CASE WHEN ? IN ('', '[]') THEN secondary_keywords ELSE ? END,
                   search_intent=COALESCE(NULLIF(?, ''), search_intent),
                   category=COALESCE(NULLIF(?, ''), category),
                   preview_url=COALESCE(NULLIF(?, ''), preview_url),
                   products_json=CASE WHEN ? IN ('', '[]') THEN products_json ELSE ? END,
                   images_json=CASE WHEN ? IN ('', '[]') THEN images_json ELSE ? END,
                   sources_json=CASE WHEN ? IN ('', '[]') THEN sources_json ELSE ? END,
                   qc_report_json=CASE WHEN ? IN ('', '{}') THEN qc_report_json ELSE ? END,
                   qc_status=COALESCE(NULLIF(?, ''), qc_status),
                   cost_usd=?, revision_count=?, updated_at=?
                   WHERE id=?""",
                (fields["wp_post_id"], fields["status"], safe_title, fields["seo_title"],
                 fields["meta_description"], fields["slug"], fields["focus_keyword"],
                 fields["secondary_keywords"], fields["secondary_keywords"],
                 fields["search_intent"], fields["category"], fields["preview_url"],
                 fields["products_json"], fields["products_json"],
                 fields["images_json"], fields["images_json"],
                 fields["sources_json"], fields["sources_json"],
                 fields["qc_report_json"], fields["qc_report_json"],
                 fields["qc_status"], total_cost, rev, now, existing["id"]),
            )
            art_id = existing["id"]
        else:
            cur = con.execute(
                """INSERT INTO articles (
                   pipeline_run_id, wp_post_id, status, title, seo_title, meta_description, slug,
                   focus_keyword, secondary_keywords, search_intent, category, preview_url,
                   products_json, images_json, sources_json, qc_report_json, qc_status,
                   cost_usd, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, fields["wp_post_id"], fields["status"], fields["title"], fields["seo_title"],
                 fields["meta_description"], fields["slug"], fields["focus_keyword"],
                 fields["secondary_keywords"], fields["search_intent"], fields["category"],
                 fields["preview_url"], fields["products_json"], fields["images_json"],
                 fields["sources_json"], fields["qc_report_json"], fields["qc_status"],
                 fields["cost_usd"], now, now),
            )
            art_id = cur.lastrowid
        row = core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (art_id,)))
    return _hydrate(row)


def update_article_images(article_id: int, images: list[dict]) -> dict | None:
    now = core_db.now()
    with database.tx() as con:
        existing = core_db.one(con.execute("SELECT id FROM articles WHERE id = ?", (article_id,)))
        if not existing:
            return None
        con.execute(
            "UPDATE articles SET images_json = ?, updated_at = ? WHERE id = ?",
            (_dumps(images, []), now, article_id),
        )
        row = core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (article_id,)))
    return _hydrate(row)


def record_decision(article_id: int, status: str, *, user_id: int | None = None,
                    feedback: str = "", published_url: str | None = None) -> dict | None:
    now = core_db.now()
    with database.tx() as con:
        existing = core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (article_id,)))
        if not existing:
            return None
        con.execute(
            """UPDATE articles SET status=?, feedback=COALESCE(NULLIF(?, ''), feedback),
               published_url=COALESCE(?, published_url), decided_by=COALESCE(?, decided_by),
               decided_at=?, updated_at=? WHERE id=?""",
            (status, feedback, published_url, user_id, now, now, article_id),
        )
        row = core_db.one(con.execute("SELECT * FROM articles WHERE id = ?", (article_id,)))
    return _hydrate(row)


def stats() -> dict:
    with database.read() as con:
        rows = core_db.rows(con.execute("SELECT status, COUNT(*) AS n, SUM(cost_usd) AS cost FROM articles GROUP BY status"))
    counts = {r["status"]: r["n"] for r in rows}
    total_cost = round(sum((r["cost"] or 0.0) for r in rows), 4)
    return {
        "total": sum(counts.values()),
        "pending_topic": counts.get("pending_topic", 0),
        "producing": counts.get("producing", 0),
        "pending_approval": counts.get("pending_approval", 0),
        "revision_requested": counts.get("revision_requested", 0),
        "published": counts.get("published", 0),
        "rejected": counts.get("rejected", 0),
        "failed": counts.get("failed", 0),
        "total_cost_usd": total_cost,
    }


def _dumps(val, default) -> str:
    if isinstance(val, str):
        return val
    return json.dumps(default if val is None else val, ensure_ascii=False)


def _loads(raw: str | None, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _hydrate(row: dict) -> dict:
    return {
        **row,
        "secondary_keywords": _loads(row.get("secondary_keywords"), []),
        "products": _loads(row.get("products_json"), []),
        "images": _loads(row.get("images_json"), []),
        "sources": _loads(row.get("sources_json"), []),
        "qc_report": _loads(row.get("qc_report_json"), {}),
    }
