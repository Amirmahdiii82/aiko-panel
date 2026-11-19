"""Website orders → sales with the site's exact figures (line prices, coupons, shipping, fees, refunds).
Webhooks deliver them instantly; pull_orders() reads recently changed orders as a safety net. Idempotent: one order is
one sale (by order id); later changes update or void it.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, UTC

from .. import db, ledger, notify, receipts
from . import client, matching

log = logging.getLogger("aiko.erp.site.orders")


COUNTED = {"processing", "completed", "on-hold"}       # WooCommerce has already taken these out of stock


CANCELLED = {"cancelled", "refunded", "failed", "trash"}       # trash: moved to the bin or deleted on the site


TEHRAN_OFFSET = "+03:30"


QUIET_AFTER_HOURS = 6     # a catch-up after an outage: orders older than this arrive without a message each


PULL_PAGES = 100          # pages of orders per run; a longer backlog continues at the next run from the saved cursor


def _map_line(con, product_id: int, variation_id: int | None) -> dict | None:
    if variation_id:
        row = db.one(con.execute("""SELECT id, avg_cost FROM products WHERE active = 1 AND woo_id = ?
                                    AND woo_variation_id = ?""", (product_id, variation_id)))
        if row:
            return row
    return db.one(con.execute("""SELECT id, avg_cost FROM products WHERE active = 1 AND woo_id = ?
                                 AND woo_variation_id IS NULL""", (product_id,)))


def order_figures(order: dict) -> dict:
    """The money of one order exactly as the site has it, in Toman. Line amounts are the site's own
    (not qty × a rounded unit price); `discount` is the coupon share of each line; refunds are taken off."""
    currency = order.get("currency") or client.settings().get("currency") or "IRT"
    lines = []
    for li in order.get("line_items") or []:
        qty = int(li.get("quantity") or 0)
        if qty <= 0:
            continue
        before = client.to_toman(li.get("subtotal"), currency)        # after sale price, before coupons
        after = client.to_toman(li.get("total"), currency)            # after coupons
        lines.append({"woo_id": li.get("product_id") or None, "variation_id": li.get("variation_id") or None,
                      "name": client._clean(li.get("name")), "sku": li.get("sku") or "", "qty": qty,
                      "line_total": before, "discount": max(0, before - after),
                      "unit_price": int(round(before / qty))})
    refunded = sum(abs(client.to_toman(r.get("total"), currency)) for r in order.get("refunds") or [])
    gross = client.to_toman(order.get("total"), currency)
    return {"lines": lines, "gross": gross, "refunded": refunded, "total": max(0, gross - refunded),
            "shipping": client.to_toman(order.get("shipping_total"), currency),
            "fees": sum(client.to_toman(f.get("total"), currency) for f in order.get("fee_lines") or []),
            "tax": client.to_toman(order.get("total_tax"), currency),
            "discount": client.to_toman(order.get("discount_total"), currency)}


def _items(con, fig: dict, catalog: dict | None) -> tuple[list[dict], int]:
    """The sale lines of an order (products created for site products the panel does not have yet)."""
    items, created_products = [], 0
    for li in fig["lines"]:
        mapped = _map_line(con, li["woo_id"], li["variation_id"]) if li["woo_id"] else None
        if mapped:
            pid = mapped["id"]
        elif li["woo_id"]:
            pid = matching.ensure_product(con, li, catalog)
            created_products += 1
        else:
            pid = None          # a custom line added by hand in the order
        items.append({"product_id": pid, "name": li["name"], "keep_name": True, "qty": li["qty"],
                      "unit_price": li["unit_price"], "line_total": li["line_total"], "discount": li["discount"]})
    return items, created_products


def _key(items) -> list:
    return sorted((i["product_id"] or 0, i["qty"], i["line_total"], i["discount"]) for i in items)


def _sig(fig: dict) -> str:
    """The site's own lines (not the panel's products): a split, merge or unlink of a product must not look like an edit."""
    return json.dumps(sorted([li["woo_id"] or 0, li["variation_id"] or 0, li["qty"], li["line_total"], li["discount"]]
                             for li in fig["lines"]))


def _local_ts(order: dict) -> str:
    raw = (order.get("date_created") or "")[:19]
    return f"{raw}{TEHRAN_OFFSET}" if len(raw) == 19 else db.now()


def _create_sale(con, order: dict, fig: dict, status: str, modified, catalog, quiet: bool) -> str:
    """A counted order with no sale yet: build the lines, replace a hand-made twin if there is one, create the sale."""
    oid = order["id"]
    items, created_products = _items(con, fig, catalog)
    if not items:
        return "empty"
    created = (order.get("date_created") or db.today())[:10]
    amount = sum(i["line_total"] - i["discount"] for i in items)
    twin = matching.find_twin(con, created, {i["product_id"] for i in items if i["product_id"]}, amount)
    replaced = None
    if twin:
        # keep the purchase cost the sheet knew for each product; everything else comes from the site
        old = ledger.void_replaced(con, twin["id"], f"جایگزین با سفارش سایت WEB-{order.get('number') or oid}")
        costs = {i["product_id"]: i["unit_cost"] for i in old if i["product_id"] and i["unit_cost"]}
        for it in items:
            if it["product_id"] in costs:
                it["unit_cost"] = costs[it["product_id"]]
        replaced = twin["code"]
    billing = order.get("billing") or {}
    account = (db.get_setting("channel_accounts", {}, con) or {}).get("website")
    number = order.get("number") or oid
    note = f"سفارش سایت #{number} — {order.get('payment_method_title') or ''}".strip(" —")
    if replaced:
        note += f" (جایگزین {replaced} که دستی/از اکسل ثبت شده بود)"
    sale_id = ledger.create_sale(con, {
        "code": f"WEB-{number}", "date": created, "channel": "website", "source": "site",
        "customer_name": " ".join(filter(None, [billing.get("first_name"), billing.get("last_name")])),
        "customer_phone": billing.get("phone"), "items": items,
        "discount": fig["discount"], "shipping": fig["shipping"], "total": fig["total"],
        "refunded": fig["refunded"], "fees": fig["fees"], "tax": fig["tax"],
        "paid": status != "on-hold", "account_id": account, "woo_order_id": oid, "woo_status": status,
        "note": note,
    }, None, quiet=quiet)
    con.execute("UPDATE sales SET woo_modified = ?, woo_lines = ? WHERE id = ?", (modified, _sig(fig), sale_id))
    if quiet:
        ts = _local_ts(order)
        con.execute("UPDATE sales SET created_at = ?, updated_at = ? WHERE id = ?", (ts, ts, sale_id))
        con.execute("UPDATE stock_moves SET created_at = ? WHERE ref_type = 'sale' AND ref_id = ?", (ts, sale_id))
    elif created_products:
        notify.activity(con, "sync_warning", "سفارش سایت محصول تازه‌ای داشت که در انبار ساخته شد",
                        "قیمت خرید این محصول را در انبار وارد کنید تا سود این فروش درست حساب شود.",
                        level="warning", link=f"#/erp/sales/{sale_id}", notify=True)
    if not quiet:            # past orders get theirs from "send old receipts" (Settings → Google Drive)
        con.after_commit.append(lambda: receipts.website_invoice(sale_id))
    return "replaced" if replaced else "created"


def _void_for_cancelled(con, existing: dict, status: str, modified) -> str:
    """The order was cancelled/trashed on the site: void the sale (restock unless Woo itself did not)."""
    ledger.void_sale(con, existing["id"], None, "سفارش در سایت حذف شد" if status == "trash" else f"سفارش در سایت «{status}» شد",
                     restock=not (status == "trash" and existing["woo_status"] == "completed"))   # Woo does not restock either
    if status == "trash" and not modified:       # a delete carries no time: a late older update must not revive it
        modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    con.execute("UPDATE sales SET woo_status = ?, woo_modified = COALESCE(?, woo_modified) WHERE id = ?",
                (status, modified, existing["id"]))
    return "voided"


def _update_sale(con, existing: dict, order: dict, fig: dict, status: str, modified, catalog, quiet: bool) -> str:
    """The sale exists and the order changed: rebuild lines when the site's lines changed, then sync status and money."""
    revived = status in COUNTED and existing["status"] == "void" and bool(fig["lines"])
    sig, stored, rebuilt = _sig(fig), existing["woo_lines"], False
    if status in COUNTED and fig["lines"] and (revived or (existing["status"] == "done" and stored != sig)):
        items, _ = _items(con, fig, catalog)          # only now: re-mapping may link or create products
        old_items = db.rows(con.execute("SELECT * FROM sale_items WHERE sale_id = ?", (existing["id"],)))
        # a sale from before woo_lines was kept has nothing to compare with: its panel lines decide, once
        rebuilt = bool(items) and (revived or stored is not None or _key(items) != _key(old_items))
    if rebuilt:
        costs = {i["product_id"]: i["unit_cost"] for i in old_items if i["product_id"] and i["unit_cost"]}
        for it in items:
            it["unit_cost"] = costs.get(it["product_id"])
        ledger.replace_sale_lines(con, existing["id"], items)       # same sale id and code; stock follows the new lines
        con.execute("UPDATE sales SET discount = ? WHERE id = ?", (fig["discount"], existing["id"]))
        existing = {**existing, "status": "done"}
        if not quiet:
            notify.activity(con, "sync_warning", f"سفارش سایت {existing['code']} در سایت ویرایش شد",
                            "اقلام فروش و موجودی طبق سفارش جدید اصلاح شد." if not revived else
                            "سفارش لغوشده دوباره فعال شد؛ فروش دوباره شمرده و از موجودی کم شد.",
                            level="warning", link=f"#/erp/sales/{existing['id']}", notify=True)
    elif status in COUNTED and existing["status"] == "void" and not quiet:
        notify.activity(con, "sync_warning", f"سفارش لغوشده {existing['code']} در سایت دوباره فعال شد",
                        "سفارش اقلام نداشت؛ لطفاً بررسی کنید و در صورت نیاز فروش را دوباره ثبت کنید.",
                        level="warning", link=f"#/erp/sales/{existing['id']}", notify=True)
    paid = 1 if status in ("processing", "completed") else existing["paid"]
    changed_money = (not rebuilt and existing["status"] == "done"
                     and (fig["total"], fig["refunded"]) != (existing["total"], existing["refunded"]))
    con.execute("""UPDATE sales SET woo_status = ?, paid = ?, total = ?, refunded = ?, shipping = ?, fees = ?, tax = ?,
                   woo_modified = COALESCE(?, woo_modified), updated_at = ?,
                   woo_lines = ? WHERE id = ?""",
                (status, paid, fig["total"] if existing["status"] == "done" else existing["total"], fig["refunded"],
                 fig["shipping"], fig["fees"], fig["tax"], modified, db.now(),
                 sig if existing["status"] == "done" and status in COUNTED and fig["lines"] and (rebuilt or stored in (None, sig))
                 else stored, existing["id"]))      # an edit that could not be applied stays visible for the next try
    if changed_money and not quiet:
        notify.activity(con, "sync_warning", f"مبلغ سفارش سایت {existing['code']} تغییر کرد",
                        f"{ledger.toman(existing['total'])} ← {ledger.toman(fig['total'])}"
                        + (f" (برگشت وجه {ledger.toman(fig['refunded'])})" if fig["refunded"] else ""),
                        level="warning", link=f"#/erp/sales/{existing['id']}", notify=True)
    if changed_money or rebuilt:            # a refund or a changed order: a new invoice replaces the old one
        con.after_commit.append(lambda: receipts.website_invoice(existing["id"]))
    notify.publish_after(con, {"type": "refresh", "scope": "sales"})
    return "updated"


async def process_deleted(oid) -> str:
    """order.deleted webhook (delayed, carries only the id): ask the site what the order is now before voiding."""
    try:
        async with client.Woo() as woo:
            data, _ = await woo.request("GET", f"orders/{oid}", {"_fields": client.ORDER_FIELDS})
    except client.WooError as exc:
        if exc.status != 404:
            log.warning("order %s: delete webhook skipped, the site did not answer (%s); the pull decides", oid, exc)
            return "skipped"
        return await asyncio.to_thread(process_order, {"id": oid, "status": "trash"})
    if data.get("status") == "trash":
        data = {"id": oid, "status": "trash", "date_modified_gmt": data.get("date_modified_gmt")}
        return await asyncio.to_thread(process_order, data)
    return await asyncio.to_thread(safe_process, data)


def process_order(order: dict, *, quiet: bool = False, catalog: dict | None = None) -> str:
    """Create, update or void the sale that mirrors one WooCommerce order. Returns what happened.
    `quiet` (history import): no bot messages or stock alerts, and the sale keeps the order's own time."""
    oid, status = order.get("id"), order.get("status")
    if not oid or not status:
        return "ignored"
    fig = order_figures(order)
    with db.tx() as con:
        existing = db.one(con.execute("SELECT * FROM sales WHERE woo_order_id = ?", (oid,)))
        modified = order.get("date_modified_gmt")
        if existing and modified and existing["woo_modified"] and modified < existing["woo_modified"]:
            return "stale"            # an older payload (a late webhook) must not undo a newer state
        if status in COUNTED and not existing:
            return _create_sale(con, order, fig, status, modified, catalog, quiet)
        if not existing:
            return "ignored"
        if status in CANCELLED and existing["status"] == "done":
            return _void_for_cancelled(con, existing, status, modified)
        # a repeated trash/delete: no figures to apply
        if status in CANCELLED and existing["status"] == "void" and not order.get("line_items"):
            con.execute("UPDATE sales SET woo_status = ? WHERE id = ?", (status, existing["id"]))
            return "unchanged"
        return _update_sale(con, existing, order, fig, status, modified, catalog, quiet)


_warned: set = set()      # order ids already reported as failing: one warning, not one per tick


def safe_process(order: dict, **kw) -> str:
    """process_order for the sync paths: one bad order is logged and reported once ("failed"), never stops the rest."""
    try:
        result = process_order(order, **kw)
    except Exception as exc:
        log.exception("site order %s failed", order.get("id"))
        if order.get("id") not in _warned:
            _warned.add(order.get("id"))
            reason = str(exc) if isinstance(exc, ledger.LedgerError) else exc.__class__.__name__
            with db.tx() as con:
                notify.activity(con, "sync_warning", f"سفارش سایت #{order.get('number') or order.get('id')} وارد پنل نشد",
                                f"{reason}. بررسی بعدی دوباره تلاش می‌کند.", level="warning", link="#/erp/site", notify=True)
        return "failed"
    _warned.discard(order.get("id"))
    return result


def _is_old(order: dict) -> bool:
    """Old = not changed for a while (a refund or payment on an old order is news; a catch-up after an outage is not)."""
    try:
        if order.get("date_modified_gmt"):
            changed = datetime.fromisoformat(order["date_modified_gmt"]).replace(tzinfo=UTC)
        else:
            changed = datetime.fromisoformat(order["date_created"]).replace(tzinfo=db.TZ)
    except (KeyError, TypeError, ValueError):
        return False
    return datetime.now(UTC) - changed > timedelta(hours=QUIET_AFTER_HOURS)


_orderby = "modified"       # falls back to "date" for the life of the process when the site rejects it
FAILED_KEEP = 50            # failed order ids remembered for retry; the oldest are dropped past this


async def _read_orders(woo, params: dict):
    global _orderby
    try:
        return await woo.request("GET", "orders", {**params, "orderby": _orderby})
    except client.WooError as exc:
        if _orderby != "modified" or exc.status != 400 or "orderby" not in str(exc):
            raise
    _orderby = "date"
    log.warning("the site rejects orderby=modified for orders; reading by date from now on")
    return await woo.request("GET", "orders", {**params, "orderby": _orderby})


async def pull_orders(since_iso: str | None = None) -> dict:
    s = client.settings()
    if not client.configured(s):
        return {"created": 0}
    since = since_iso or s.get("last_order_sync")
    if not since:
        since = datetime.now(UTC).replace(microsecond=0).isoformat()
        client._save_woo({"last_order_sync": since})
        return {"created": 0, "note": "از این لحظه به بعد سفارش‌ها خوانده می‌شوند"}
    started = datetime.now(UTC).replace(microsecond=0)
    # a small overlap so an order modified during the previous request is never missed
    since_dt = datetime.fromisoformat(since.replace("Z", "+00:00")) - timedelta(minutes=2)
    counts: dict[str, int] = {}
    quiet = since_iso is not None            # reading history by hand: no message per old order
    params = {"dates_are_gmt": "true", "order": "asc", "_fields": client.ORDER_FIELDS, "per_page": 100}
    after = since_dt.strftime("%Y-%m-%dT%H:%M:%S")
    failed_ids = list(s.get("failed_orders") or [])
    seen, done, failed, latest = 0, False, 0, ""

    def save(**more):
        if quiet:
            return
        dropped = failed_ids[:-FAILED_KEEP]
        if dropped:
            del failed_ids[:len(dropped)]
            names = "، ".join(f"#{i}" for i in dropped)
            log.warning("failed orders over the retry limit dropped: %s", names)
            with db.tx() as con:
                notify.activity(con, "sync_warning", "برای چند سفارش ناموفق دیگر تلاش نمی‌شود",
                                f"سفارش‌های {names} وارد پنل نشدند و از فهرست تلاش مجدد افتادند؛ دستی بررسی کنید.",
                                level="warning", link="#/erp/site", notify=True)
        client._save_woo({"failed_orders": failed_ids, **more})

    def handle(order):
        nonlocal failed
        result = safe_process(order, quiet=quiet or _is_old(order))
        counts[result] = counts.get(result, 0) + 1
        if result == "failed":
            failed += 1
            if order["id"] not in failed_ids:
                failed_ids.append(order["id"])
        elif order["id"] in failed_ids:
            failed_ids.remove(order["id"])

    async with client.Woo(s) as woo:
        for oid in list(failed_ids):            # earlier failures one by one: the cursor has moved past them
            try:
                data, _ = await woo.request("GET", f"orders/{oid}", {"_fields": client.ORDER_FIELDS})
            except client.WooError as exc:
                if exc.status == 404:
                    failed_ids.remove(oid)      # gone from the site
                else:
                    log.warning("retry of order %s failed: %s", oid, exc)      # kept for the next run
                continue
            await asyncio.to_thread(handle, data)
        page = 1
        for _ in range(PULL_PAGES):
            data, headers = await _read_orders(woo, {**params, "modified_after": after, "page": page})
            for order in data:
                await asyncio.to_thread(handle, order)
                latest = max(latest, order.get("date_modified_gmt") or "")
            seen += len(data)
            try:
                done = page >= int(headers["x-wp-totalpages"])
            except (KeyError, ValueError):
                done = len(data) < 100
            done = done or not data
            if done:
                break
            modified = (data[-1].get("date_modified_gmt") or "")[:19]
            if _orderby != "modified" or not modified:
                page += 1                       # by creation date the changed time is no cursor: plain paging
                continue
            # oldest change first: read on from the last change seen (1 s back: re-reading an order is harmless).
            # If that does not move on (a whole page shares one second) take the next page of the same window.
            nxt = (datetime.fromisoformat(modified) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
            page, after = (1, nxt) if nxt > after else (page + 1, after)
            if _orderby == "modified":
                save(last_order_sync=f"{modified}+00:00")
    if done:
        save(last_order_sync=started.isoformat())
    else:       # by date there is no cursor in the loop: without this a long backlog re-reads the same first pages
        save(**({"last_order_sync": f"{latest[:19]}+00:00"} if _orderby == "date" and latest else {}))
    if seen:
        client.wlog("pull_orders", True, f"{seen} سفارش بررسی شد: {counts}" + ("" if done else " (ادامه در بررسی بعدی)"))
    return counts
