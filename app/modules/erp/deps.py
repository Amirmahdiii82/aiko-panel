"""Who is calling an ERP endpoint: the core user plus their ERP role and staff profile."""
from datetime import date, datetime, timedelta

from fastapi import Depends, HTTPException, Request

from ...core import auth
from . import db

_require_any = auth.require("erp")
_require_admin = auth.require("erp", "admin")


def with_profile(user: dict) -> dict:
    with db.read() as con:
        row = db.one(con.execute("SELECT partner_id, account_id, commission_pct FROM staff WHERE user_id = ?",
                                 (user["id"],))) or {}
    return {**user, "partner_id": row.get("partner_id"), "account_id": row.get("account_id"),
            "commission_pct": row.get("commission_pct") or 0}


def erp_user(request: Request) -> dict:
    return with_profile(_require_any(request))


def erp_admin(request: Request) -> dict:
    return with_profile(_require_admin(request))


User = Depends(erp_user)
Admin = Depends(erp_admin)


# ---------------------------------------------------------------- role rules (admin = owner, anything else = seller)

SELLER_PRODUCT_FIELDS = ("id", "sku", "name", "brand", "category", "price", "stock", "low_stock", "image", "woo_id",
                         "woo_state", "woo_in_stock", "active", "sold_30")
SELLER_CHANNELS = ("in_person", "instagram", "agent", "other")
SELLER_BACKDATE_DAYS = 3
SELLER_VOID_MINUTES = 15


def is_admin(user: dict) -> bool:
    return user["role"] == "admin"


def seller_view_product(user: dict, p: dict) -> dict:
    """Sellers see the sellable columns only (no cost, supplier or margin figures)."""
    return p if is_admin(user) else {k: p.get(k) for k in SELLER_PRODUCT_FIELDS}


def sale_scope(user: dict, requested_seller_id: int = 0) -> int:
    """The seller_id a sales query is limited to (0 = everyone): sellers see their own sales only."""
    return requested_seller_id if is_admin(user) else user["id"]


def hide_costs(user: dict, sale: dict, items: list | None = None) -> None:
    """Sellers never see what an item cost the shop."""
    if is_admin(user):
        return
    sale.pop("cogs", None)
    for i in items or []:
        i.pop("unit_cost", None)


def sale_body_for(user: dict, body: dict) -> dict:
    """Apply who-may-set-what to a new sale body (mutates and returns it)."""
    if is_admin(user):
        body.pop("woo_order_id", None)
        if not body.get("account_id"):
            body["account_id"] = (db.get_setting("channel_accounts", {}) or {}).get(body.get("channel") or "in_person")
        return body
    today = date.fromisoformat(db.today())
    day = body.get("date") or today.isoformat()
    if not (today - timedelta(days=SELLER_BACKDATE_DAYS)).isoformat() <= day[:10] <= today.isoformat():
        raise HTTPException(400, "فقط فروش‌های سه روز اخیر را می‌توانید ثبت کنید")
    body.update(seller_id=user["id"], account_id=user["account_id"])
    if body.get("channel") not in SELLER_CHANNELS:
        body["channel"] = "agent"
    for k in ("code", "total", "woo_order_id", "unit_cost", "fees", "refunded", "source"):
        body.pop(k, None)
    for it in body.get("items") or []:
        if isinstance(it, dict):
            for k in ("unit_cost", "line_total", "keep_name"):
                it.pop(k, None)
    return body


def check_can_void(user: dict, sale: dict) -> None:
    """A seller can undo their own sale for 15 minutes (typo, wrong product, ...); the owner any time."""
    if is_admin(user):
        return
    age = datetime.now(db.TZ) - datetime.fromisoformat(sale["created_at"])
    if sale["seller_id"] != user["id"] or age > timedelta(minutes=SELLER_VOID_MINUTES):
        raise HTTPException(403, "برای ابطال این فروش با مدیر هماهنگ کنید")


def check_can_view_sale(user: dict, sale: dict | None) -> dict:
    if not sale or (not is_admin(user) and sale["seller_id"] != user["id"]):
        raise HTTPException(404, "فروش پیدا نشد")
    return sale
