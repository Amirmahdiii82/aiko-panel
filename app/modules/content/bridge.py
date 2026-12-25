"""Signed bridge between Aiko Panel (Iran) and n8n (Aeza Sweden).

Supports BOTH:
* `X-Aiko-Secret: <secret>` — native n8n `httpHeaderAuth` credential (zero JS crypto needed in n8n).
* `X-Aiko-Signature: sha256=<hmac>` — HMAC-SHA256 over request body.
"""
import hashlib
import hmac
import json
import logging
import secrets

import httpx

from ...core import config as core_config
from ...core import integrations
from . import db

log = logging.getLogger("aiko.content.bridge")
SETTINGS_KEY = "n8n_bridge"


class BridgeError(ValueError):
    """User-facing configuration or bridge communication error."""


def settings() -> dict:
    s = db.database.get_setting(SETTINGS_KEY, {}) or {}
    base = (s.get("n8n_base_url") or core_config.env("N8N_BASE_URL") or "https://n8n.infinitcode.ir").rstrip("/")
    return {
        "n8n_base_url": base,
        "trigger_webhook": (s.get("trigger_webhook") or f"{base}/webhook/aiko-blog-trigger").strip(),
        "produce_webhook": (s.get("produce_webhook") or f"{base}/webhook/aiko-blog-produce").strip(),
        "publish_webhook": (s.get("publish_webhook") or f"{base}/webhook/aiko-blog-decision").strip(),
        "tg_generate_webhook": (s.get("tg_generate_webhook") or f"{base}/webhook/aiko-tg-generate").strip(),
        "tg_admin_webhook": (s.get("tg_admin_webhook") or f"{base}/webhook/aiko-tg-admin").strip(),
        "bridge_secret": (s.get("bridge_secret") or core_config.env("AIKO_BRIDGE_SECRET")).strip(),
        "wp_mcp_url": (s.get("wp_mcp_url") or core_config.env("WP_MCP_URL") or "https://aikocosmetics.ir/wp-json/easy-mcp-ai/v1/mcp").strip(),
        "wp_mcp_token": (s.get("wp_mcp_token") or core_config.env("WP_MCP_TOKEN")).strip(),
        "wp_url": (s.get("wp_url") or core_config.env("WP_URL") or core_config.env("WOO_URL") or "https://aikocosmetics.ir").strip().rstrip("/"),
        "wp_app_user": (s.get("wp_app_user") or core_config.env("WP_APP_USER")).strip(),
        "wp_app_password": (s.get("wp_app_password") or core_config.env("WP_APP_PASSWORD")).strip(),
    }


def public_settings() -> dict:
    s = settings()
    return {
        "n8n_base_url": s["n8n_base_url"],
        "trigger_webhook": s["trigger_webhook"],
        "produce_webhook": s["produce_webhook"],
        "publish_webhook": s["publish_webhook"],
        "secret_set": bool(s["bridge_secret"]),
        "configured": bool(s["n8n_base_url"] and s["bridge_secret"]),
        "wp_mcp_url": s["wp_mcp_url"],
        "wp_mcp_configured": bool(s["wp_mcp_token"]),
        "wp_rest_configured": bool(s["wp_app_user"] and s["wp_app_password"]),
    }


def save_settings(changes: dict) -> dict:
    current = db.database.get_setting(SETTINGS_KEY, {}) or {}
    for k in ("n8n_base_url", "trigger_webhook", "produce_webhook", "publish_webhook", "wp_mcp_url", "wp_url", "wp_app_user"):
        if k in changes and isinstance(changes[k], str) and changes[k].strip():
            current[k] = changes[k].strip().rstrip("/") if k != "wp_app_user" else changes[k].strip()
    if changes.get("regenerate_secret"):
        current["bridge_secret"] = secrets.token_hex(32)
    elif isinstance(changes.get("bridge_secret"), str) and changes["bridge_secret"].strip():
        current["bridge_secret"] = changes["bridge_secret"].strip()
    if isinstance(changes.get("wp_mcp_token"), str) and changes["wp_mcp_token"].strip():
        current["wp_mcp_token"] = changes["wp_mcp_token"].strip()
    if isinstance(changes.get("wp_app_password"), str) and changes["wp_app_password"].strip():
        current["wp_app_password"] = changes["wp_app_password"].strip()
    db.database.set_setting(SETTINGS_KEY, current)
    return public_settings()


def sign_bytes(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_request(body: bytes, *, secret_header: str | None = None, signature_header: str | None = None) -> bool:
    secret = settings()["bridge_secret"]
    if not secret:
        return False
    if secret_header and hmac.compare_digest(secret.encode("utf-8"), secret_header.strip().encode("utf-8")):
        return True
    if signature_header:
        provided = signature_header.strip()
        if provided.startswith("sha256="):
            provided = provided[7:]
        expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, provided)
    return False


async def post_to_n8n(url: str, payload: dict) -> tuple[bool, str]:
    """Send a JSON event to an n8n webhook with both X-Aiko-Secret (Header Auth) and X-Aiko-Signature."""
    s = settings()
    if not s["bridge_secret"]:
        return False, "کلید امنیتی اتصال n8n تنظیم نشده است (تنظیمات ← مجله و محتوا)."
    if not url:
        return False, "آدرس وب‌هوک n8n تنظیم نشده است."
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Aiko-Secret": s["bridge_secret"],
        "X-Aiko-Signature": sign_bytes(raw, s["bridge_secret"]),
        "User-Agent": integrations.UA,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10), trust_env=False) as client:
            r = await client.post(url, content=raw, headers=headers)
        if 200 <= r.status_code < 300:
            return True, "ارسال شد"
        return False, f"پاسخ n8n ناموفق بود (HTTP {r.status_code})"
    except httpx.HTTPError as exc:
        if integrations.proxy_url():
            try:
                async with integrations.abroad_client(timeout=httpx.Timeout(20, connect=12)) as client:
                    r = await client.post(url, content=raw, headers=headers)
                if 200 <= r.status_code < 300:
                    return True, "ارسال شد"
                return False, f"پاسخ n8n ناموفق بود (HTTP {r.status_code})"
            except httpx.HTTPError as exc2:
                log.warning("n8n webhook unreachable (direct+proxy): %s / %s", exc.__class__.__name__, exc2.__class__.__name__)
                return False, f"اتصال به سرور n8n برقرار نشد ({exc2.__class__.__name__})"
        log.warning("n8n webhook unreachable: %s", exc.__class__.__name__)
        return False, f"اتصال به سرور n8n برقرار نشد ({exc.__class__.__name__})"
