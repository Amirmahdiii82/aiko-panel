"""ERP HTTP API (mounted at /api/erp). Login, users, uploads and the live stream are core endpoints.

Handlers parse input, call a function in queries/ledger/reports and return. Pure-database handlers are plain `def`
(run in the thread pool); the few `async def` ones await the site or call loop-only code (`stock.touch`)."""
import asyncio
import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from ...core import drive, events
from . import config, db, deps, exporter, ledger, queries, receipts, reports, statements
from .deps import Admin, User
from .site import client, history, orders, stock

router = APIRouter()
Json = Annotated[dict, Body()]          # a JSON object; anything else is a 422 through the app's validation handler


class AdjustBody(BaseModel):
    set_to: int | None = None
    delta: int | None = None
    reason: str | None = None


class MergeBody(BaseModel):
    into: int


class ProductRef(BaseModel):
    product_id: int


class PullBody(BaseModel):
    since: str | None = None


class VoidBody(BaseModel):
    reason: str | None = None


class ReceiptBody(BaseModel):
    receipt: str | None = None


class StaffBody(BaseModel):
    partner_id: int | None = None
    account_id: int | None = None
    commission_pct: float | None = None


class PartnerRow(BaseModel):
    id: int
    name: str | None = None
    share: int | float | None = None


# ---------------------------------------------------------------- boot data for the ERP screens

@router.get("/me")
def me(user=User):
    data = queries.boot_data()
    woo_s = client.settings()
    if not deps.is_admin(user):
        data["accounts"] = [a for a in data["accounts"] if a["id"] == user["account_id"]]
        data["users"] = [u for u in data["users"] if u["id"] == user["id"]]
    return {"user": user, **{k: data[k] for k in ("accounts", "partners", "users")},
            "channels": ledger.CHANNELS, "settings": data["settings"], "brands": data["brands"],
            "suppliers": data["suppliers"], "today": db.today(),
            "site": {"configured": client.configured(woo_s), "url": woo_s.get("url")}}


@router.get("/staff")
def staff(user=Admin):
    return queries.staff_list()


@router.put("/staff/{user_id}")
def staff_update(user_id: int, body: StaffBody, user=Admin):
    queries.update_staff(user_id, body.model_dump(exclude_unset=True))
    return {"ok": True}


@router.get("/dashboard")
def dashboard(days: int = 30, channel: str = "", user=User):
    return queries.dashboard(user, days, channel)


# ---------------------------------------------------------------- products

@router.get("/products")
def products(q: str = "", include_inactive: bool = False, user=User):
    return [deps.seller_view_product(user, r) for r in queries.product_list(q, include_inactive)]


@router.get("/products/{product_id}")
def product_detail(product_id: int, user=User):
    data = queries.product_detail(product_id)
    if not deps.is_admin(user):
        return {"product": deps.seller_view_product(user, data["product"]), "moves": [], "stats": None}
    return data


@router.post("/products")
def create_product(body: Json, user=Admin):
    with db.tx() as con:
        pid = ledger.create_product(con, body, user["id"])
    return {"id": pid}


@router.put("/products/{product_id}")
def update_product(product_id: int, body: Json, user=Admin):
    with db.tx() as con:
        ledger.update_product(con, product_id, body, user["id"])
    return {"ok": True}


@router.post("/products/{product_id}/adjust")
def adjust(product_id: int, body: AdjustBody, user=Admin):
    with db.tx() as con:
        p = ledger.adjust_stock(con, product_id, set_to=body.set_to, delta=body.delta or 0, reason=body.reason or "",
                                user=user)
    return {"stock": p["stock"]}


@router.post("/products/{product_id}/split")
def split(product_id: int, body: Json, user=Admin):
    with db.tx() as con:
        ids = ledger.split_product(con, product_id, body.get("variants") or [], user)
    return {"ids": ids}


@router.post("/products/{product_id}/push")
def push_product(product_id: int, user=Admin):
    """Send this product's stock to the site again (after an error)."""
    queries.mark_product_pending(product_id)
    _push_soon()
    return {"ok": True}


def _push_soon() -> None:
    """Push pending stock now (an explicit user action)."""
    async def run():
        try:
            async with client.sync_lock():
                await stock.push_pending()
        except Exception as exc:  # shown in the site log
            client.wlog("push_stock", False, str(exc))
    events.run_soon(run)


@router.post("/products/{product_id}/merge")
def merge_product(product_id: int, body: MergeBody, user=Admin):
    """Merge this product into another one (the same item recorded twice)."""
    with db.tx() as con:
        ledger.merge_products(con, product_id, body.into, user)
    return {"ok": True}


# ---------------------------------------------------------------- sales


@router.get("/sales")
def sales(start: str = "", end: str = "", channel: str = "", q: str = "", status: str = "", seller_id: int = 0,
          unpaid: bool = False, limit: int = 300, user=User):
    rows = queries.sale_list(start, end, channel, q, status, deps.sale_scope(user, seller_id), unpaid, limit)
    for r in rows:
        deps.hide_costs(user, r)
    return rows


@router.get("/sales/{sale_id}")
def sale_detail(sale_id: int, user=User):
    sale, items = queries.sale_detail(sale_id)
    deps.check_can_view_sale(user, sale)
    deps.hide_costs(user, sale, items)
    return {"sale": sale, "items": items, "drive": drive.link(receipts.ref("sale", sale_id))}


def _reject_reserved_code(body: dict) -> None:
    """S-<n> / P-<n> belong to the automatic codes: a typed one would collide with a later code-less document."""
    if re.match(r"\s*[SP]-", str(body.get("code") or ""), re.I):
        raise HTTPException(400, "کدهای با پیشوند S- و P- برای کدگذاری خودکار رزرو شده‌اند؛ کد دیگری بزنید")


@router.post("/sales")
def create_sale(body: Json, user=User):
    _reject_reserved_code(body)
    deps.sale_body_for(user, body)
    with db.tx() as con:
        sale_id = ledger.create_sale(con, body, user)
    receipts.send("sale", sale_id)
    return {"id": sale_id}


@router.put("/sales/{sale_id}")
def update_sale(sale_id: int, body: Json, user=Admin):
    with db.tx() as con:
        ledger.update_sale(con, sale_id, body, user)
    return {"ok": True}


@router.post("/sales/{sale_id}/void")
def void_sale(sale_id: int, body: VoidBody, user=User):
    deps.check_can_void(user, queries.get_sale(sale_id))
    with db.tx() as con:
        ledger.void_sale(con, sale_id, user, body.reason or "")
    return {"ok": True}


# ---------------------------------------------------------------- purchases


@router.get("/purchases")
def purchases(start: str = "", end: str = "", q: str = "", user=Admin):
    return queries.purchase_list(start, end, q)


@router.get("/purchases/{purchase_id}")
def purchase_detail(purchase_id: int, user=Admin):
    pur, items = queries.purchase_detail(purchase_id)
    return {"purchase": pur, "items": items, "drive": drive.link(receipts.ref("purchase", purchase_id))}


@router.post("/purchases")
def create_purchase(body: Json, user=Admin):
    _reject_reserved_code(body)
    with db.tx() as con:
        pid = ledger.create_purchase(con, body, user)
    receipts.send("purchase", pid)
    return {"id": pid}


@router.post("/purchases/{purchase_id}/void")
def void_purchase(purchase_id: int, user=Admin):
    with db.tx() as con:
        ledger.void_purchase(con, purchase_id, user)
    return {"ok": True}


# ---------------------------------------------------------------- expenses


@router.get("/expenses")
def expenses(start: str = "", end: str = "", category: str = "", account_id: int = 0, q: str = "",
             include_inventory: bool = True, user=Admin):
    return queries.expense_list(start, end, category, account_id, q, include_inventory)


@router.post("/expenses")
def create_expense(body: Json, user=Admin):
    with db.tx() as con:
        eid = ledger.save_expense(con, body, user)
    receipts.send("expense", eid)
    return {"id": eid}


@router.put("/expenses/{expense_id}")
def update_expense(expense_id: int, body: Json, user=Admin):
    with db.tx() as con:
        ledger.save_expense(con, body, user, expense_id)
    receipts.send("expense", expense_id)
    return {"ok": True}


@router.put("/{kind}/{rec_id}/receipt")
def set_receipt(kind: str, rec_id: int, body: ReceiptBody, user=Admin):
    """Add, replace or remove the receipt of a purchase, sale or expense after it was recorded."""
    kinds = {"purchases": "purchase", "sales": "sale", "expenses": "expense"}
    if kind not in kinds:
        raise HTTPException(404)
    receipts.attach(kinds[kind], rec_id, body.receipt, user)
    return {"ok": True, "drive": drive.link(receipts.ref(kinds[kind], rec_id))}


@router.delete("/expenses/{expense_id}")
def delete_expense(expense_id: int, user=Admin):
    queries.delete_expense(expense_id, user)
    drive.forget(receipts.ref("expense", expense_id))
    return {"ok": True}


# ---------------------------------------------------------------- money


@router.get("/money")
def money(user=Admin):
    return queries.money_overview()


@router.get("/accounts/{account_id}/flows")
def account_flows(account_id: int, user=Admin):
    return queries.account_flows(account_id)


@router.post("/accounts")
def create_account(body: Json, user=Admin):
    return {"id": queries.create_account(body)}


@router.put("/accounts/{account_id}")
def update_account(account_id: int, body: Json, user=Admin):
    queries.update_account(account_id, body)
    return {"ok": True}


@router.post("/capital")
def create_capital(body: Json, user=Admin):
    with db.tx() as con:
        cid = ledger.save_capital(con, body, user)
    return {"id": cid}


@router.delete("/capital/{capital_id}")
def delete_capital(capital_id: int, user=Admin):
    queries.delete_capital(capital_id, user)
    return {"ok": True}


@router.post("/transfers")
def create_transfer(body: Json, user=Admin):
    with db.tx() as con:
        tid = ledger.save_transfer(con, body, user)
    return {"id": tid}


@router.delete("/transfers/{transfer_id}")
def delete_transfer(transfer_id: int, user=Admin):
    queries.delete_transfer(transfer_id, user)
    return {"ok": True}


# ---------------------------------------------------------------- reports


@router.get("/reports")
def report(period: str = "month", start: str = "", end: str = "", user=Admin):
    s, e, label = reports.period_bounds(period, start, end)
    with db.read() as con:
        return reports.report(con, s, e, label)


@router.get("/statements")
def financial_statements(period: str = "month", start: str = "", end: str = "", user=Admin):
    """Balance sheet (at the end of the period), income statement and cash flow for the period."""
    s, e, label = reports.period_bounds(period, start, end)
    with db.read() as con:
        return statements.statements(con, s, e, label)


@router.get("/statements.xlsx")
def financial_statements_xlsx(period: str = "month", start: str = "", end: str = "", user=Admin):
    s, e, label = reports.period_bounds(period, start, end)
    with db.read() as con:
        data = statements.statements(con, s, e, label)
    return Response(statements.workbook_bytes(data),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="aiko-statements-{s}-{e}.xlsx"'})


# ---------------------------------------------------------------- WooCommerce


def _woo_public(s: dict) -> dict:
    out = {k: v for k, v in s.items() if k not in ("secret", "webhook_secret", "key")}
    out["secret_set"] = bool(s.get("secret"))
    out["key_set"] = bool(s.get("key"))
    out["webhook_secret"] = s.get("webhook_secret") or ""
    return out


@router.get("/woo")
def woo_status(request: Request, user=Admin):
    s = client.settings()
    data = queries.woo_counts()
    catalog = db.get_setting("woo_catalog", {}) or {}
    return {"settings": _woo_public(s), "configured": client.configured(s), "counts": data["counts"],
            "sales": data["sales"], "log": data["log"],
            "webhook_url": _webhook_url(request), "catalog_fetched_at": catalog.get("fetched_at"),
            "catalog_source": catalog.get("source"), "full_sync": history.state(), "review": data["review"],
            "missing_codes": len(stock.missing_codes()), "stock_count": data["stock_count"],
            "busy": client.sync_lock().locked()}


def _webhook_url(request: Request) -> str:
    return f"{config.PUBLIC_URL or str(request.base_url).rstrip('/')}/api/erp/woo/webhook"


@router.put("/woo")
def woo_save(body: Json, user=Admin):
    """Sync options only. The site address and keys are the shared connection (PUT /api/integrations)."""
    if "pull_minutes" in body:
        try:
            body["pull_minutes"] = stock.pull_minutes(body["pull_minutes"])
        except ValueError:
            raise HTTPException(
                400, f"فاصلهٔ بررسی سایت باید عددی صحیح بین {stock.PULL_MINUTES[0]} تا {stock.PULL_MINUTES[-1]} دقیقه باشد"
            ) from None
    queries.save_woo_options(body)
    stock.wake()                       # thread-safe (call_soon_threadsafe)
    return _woo_public(client.settings())


@router.post("/woo/sync-now")
async def woo_sync_now(request: Request, user=Admin):
    """Orders, every product's stock, and what is waiting to be sent — right now."""
    if client.sync_lock().locked():
        raise client.WooError("یک همگام‌سازی همین الان در حال انجام است؛ چند لحظه دیگر دوباره بزنید")
    return await stock.sync_now(_webhook_url(request))


@router.post("/woo/codes")
async def woo_codes(user=Admin):
    """Write the panel's product codes (SKU) on the site where the site has none, now and for new products."""
    if client.sync_lock().locked():
        raise client.WooError("یک همگام‌سازی همین الان در حال انجام است؛ چند لحظه دیگر دوباره بزنید")
    return await stock.start_codes()


@router.post("/woo/webhooks")
async def woo_webhooks(request: Request, user=Admin):
    """Create the site's webhooks to this panel (orders and product changes arrive instantly)."""
    return await client.ensure_webhooks(_webhook_url(request))


@router.post("/woo/full-sync")
def woo_full_sync(user=Admin):
    history.start(user)                # jobs.spawn is safe from the thread pool
    return {"ok": True, "state": history.state()}


@router.get("/woo/catalog")
def woo_catalog(user=Admin):
    catalog = db.get_setting("woo_catalog", {}) or {}
    linked, sugg = queries.woo_linked_and_suggestions(catalog)
    used = {(p["woo_id"], p["woo_variation_id"]) for p in linked}
    whole_linked = {w for w, v in used if v is None}          # product linked as a whole: its colors are covered
    color_linked = {w for w, v in used if v is not None}      # some colors linked: the whole product is not offered
    items = catalog.get("items") or []
    unlinked_site = [e for e in items if (e["woo_id"], e["variation_id"]) not in used
                     and not (e["variation_id"] and e["woo_id"] in whole_linked)
                     and not (e["variation_id"] is None and e["woo_id"] in color_linked)]
    return {"fetched_at": catalog.get("fetched_at"), "source": catalog.get("source"), "items": items,
            "linked": linked, "suggestions": sugg, "unlinked_site": unlinked_site}


@router.post("/woo/link")
async def woo_link(body: Json, user=Admin):
    # async on purpose: stock.touch() mutates loop-owned state and must run on the event-loop thread
    links = body.get("links") or [body]
    catalog = db.get_setting("woo_catalog", {}) or {}
    done, skipped = queries.link_products(links, catalog, user)
    stock.touch([link.get("woo_id") for link in links])
    return {"ok": True, "count": done, "skipped": skipped}


@router.post("/woo/unlink")
def woo_unlink(body: ProductRef, user=Admin):
    queries.unlink_product(body.product_id)
    return {"ok": True}


@router.post("/woo/pull")
async def woo_pull(body: PullBody, user=Admin):
    if body.since:
        return await orders.pull_orders(f"{body.since}T00:00:00+00:00")
    return await orders.pull_orders()


@router.post("/woo/webhook", include_in_schema=False)
async def woo_webhook(request: Request):
    body = await request.body()
    if not request.headers.get("x-wc-webhook-topic"):
        return {"ok": True}          # WooCommerce "ping" when the webhook is saved
    if not client.verify_webhook(body, request.headers.get("x-wc-webhook-signature")):
        client.wlog("webhook", False, "امضای وب‌هوک نامعتبر بود (Secret را چک کنید)")
        raise HTTPException(401, "bad signature")
    topic = request.headers.get("x-wc-webhook-topic", "")
    data = json.loads(body or b"{}")
    if topic == "order.deleted":           # the payload is just {"id": ...}: void the sale like a cancelled order
        result = await asyncio.to_thread(orders.process_order, {"id": data.get("id"), "status": "trash"})
        client.wlog("webhook", True, f"{topic} #{data.get('id')}: {result}")
    elif topic.startswith("order."):
        # a failing order: the pull retries it, the site is not told to resend
        result = await asyncio.to_thread(orders.safe_process, data)
        client.wlog("webhook", result != "failed", f"{topic} #{data.get('number') or data.get('id')} ({data.get('status')}): {result}")
    elif topic.startswith("product."):
        # stock, price or a new color changed on the site: read that product again within seconds
        woo_id = data.get("parent_id") or data.get("id")
        if not stock.is_own_echo(woo_id):
            stock.touch([woo_id])
    return {"ok": True}


# ---------------------------------------------------------------- settings, partners

EDITABLE_SETTINGS = {"shop", "product_categories", "expense_categories", "channel_accounts"}


@router.put("/settings/{key}")
def save_setting(key: str, value: Annotated[Any, Body()], user=Admin):
    if key not in EDITABLE_SETTINGS:
        raise HTTPException(404, "تنظیم ناشناخته")
    if key == "channel_accounts" and not (isinstance(value, dict) and all(
            isinstance(k, str) and (v is None or isinstance(v, int) and not isinstance(v, bool)) for k, v in value.items())):
        raise HTTPException(400, "تنظیم حساب کانال‌ها نامعتبر است")
    db.set_setting(key, value)
    return {"ok": True}


@router.put("/partners")
def partners_bulk(body: list[PartnerRow], user=Admin):
    """Save all partners at once (shares must add up to 100, so they cannot be changed one by one)."""
    queries.save_partners([p.model_dump() for p in body], user)
    return {"ok": True}


# ---------------------------------------------------------------- export


@router.get("/export.xlsx")
def export_xlsx(user=Admin):
    data = exporter.workbook_bytes()
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="aiko-{db.today()}.xlsx"'})
