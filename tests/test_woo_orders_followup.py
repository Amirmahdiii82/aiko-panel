"""Site orders: edits, status changes, replaced typed sales, stale payloads, failing orders, health, catch-up."""
import asyncio
import copy

import pytest

from app.modules.erp import db, ledger, statements
from app.modules.erp.site import client, orders, stock

from .test_characterize_site import _linked, _order, _sale, _stock, run
from .test_woo_review import _pl


def _lines(oid):
    with db.read() as con:
        return [tuple(r) for r in con.execute("""SELECT i.product_id, i.qty, i.line_total, i.unit_cost FROM sale_items i
                 JOIN sales s ON s.id = i.sale_id WHERE s.woo_order_id = ? ORDER BY i.id""", (oid,))]


def _full(oid):
    with db.read() as con:
        return db.one(con.execute("SELECT * FROM sales WHERE woo_order_id = ?", (oid,)))


# ---------------------------------------------------------------- WOO-02 + BUG-06

def test_order_edited_on_the_site_rebuilds_lines_cogs_and_stock(fake_woo):
    a, b = _linked(), _linked("براش", woo_id=11)
    orders.process_order(_order(1, qty=1, shipping="0"))
    first = _full(1)
    assert _stock(a)["stock"] == 9 and first["cogs"] == 100_000
    edited = _order(1, qty=2, shipping="0")
    edited["line_items"].append({"product_id": 11, "variation_id": 0, "name": "براش", "quantity": 1,
                                 "subtotal": "70000", "total": "70000"})
    edited["total"] = str(2 * 540_000 + 70_000)
    assert orders.process_order(edited) == "updated"
    after = _full(1)
    print("BEFORE", first["subtotal"], first["cogs"], 9, "AFTER", after["subtotal"], after["cogs"], _stock(a)["stock"])
    assert after["id"] == first["id"] and after["code"] == first["code"] and after["status"] == "done"
    assert after["subtotal"] == 2 * 540_000 + 70_000 and after["cogs"] == 300_000 and after["total"] == 1_150_000
    assert (_stock(a)["stock"], _stock(b)["stock"]) == (8, 9) and _stock(a)["woo_state"] == "pending"
    assert [(l[0], l[1]) for l in _lines(1)] == [(a, 2), (b, 1)]
    edited["line_items"].pop()                                  # an item removed again: its stock comes back
    edited["total"] = str(2 * 540_000)
    orders.process_order(edited)
    assert _stock(b)["stock"] == 10 and _full(1)["cogs"] == 200_000


def test_unchanged_order_does_not_touch_lines(fake_woo):
    pid = _linked()
    orders.process_order(_order(2, qty=1))
    with db.read() as con:
        before = con.execute("SELECT COUNT(*), MAX(id) FROM stock_moves").fetchone()[:]
    orders.process_order(_order(2, qty=1))
    with db.read() as con:
        assert con.execute("SELECT COUNT(*), MAX(id) FROM stock_moves").fetchone()[:] == before


def test_cancelled_order_coming_back_is_counted_again_and_counted_one_voided(fake_woo):
    pid = _linked()
    orders.process_order(_order(3, qty=2))
    sale = _full(3)
    assert orders.process_order({**_order(3, qty=2), "status": "refunded"}) == "voided" and _stock(pid)["stock"] == 10
    assert orders.process_order(_order(3, qty=2)) == "updated"
    back = _full(3)
    assert back["status"] == "done" and back["id"] == sale["id"] and back["cogs"] == 200_000 and _stock(pid)["stock"] == 8
    assert orders.process_order(_order(3, qty=3)) == "updated" and _stock(pid)["stock"] == 7


# ---------------------------------------------------------------- BUG-19

def test_typed_sale_replaced_by_its_site_order_is_voided_not_deleted(fake_woo):
    pid = _linked()
    with db.tx() as con:
        typed = ledger.create_sale(con, {"channel": "website", "date": "2026-10-20", "shipping": 0,
                                         "items": [{"product_id": pid, "qty": 2, "unit_price": 540_000}]}, None, quiet=True)
    before = (_stock(pid)["stock"], _pl())
    orders.process_order(_order(4, qty=2, shipping="0"))
    after = (_stock(pid)["stock"], _pl())
    print("BEFORE", before, "AFTER", after)
    with db.read() as con:
        row = db.one(con.execute("SELECT code, status, note FROM sales WHERE id = ?", (typed,)))
    assert row["status"] == "void" and "WEB-4" in row["note"]
    assert before == after                                      # no double counting, same stock, same cost
    with db.tx() as con:
        other = ledger.create_sale(con, {"items": [{"product_id": pid, "qty": 1, "unit_price": 1}]}, None, quiet=True)
    assert other not in (typed, _full(4)["id"])
    assert _full(4)["cogs"] == 200_000


# ---------------------------------------------------------------- WOO-03

def test_order_arriving_between_the_pull_and_the_push_is_not_lost(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_compared", True)
    fake_woo.add(10, "رژ لب", 10)
    pid = _linked()
    with db.tx() as con:
        con.execute("UPDATE products SET woo_state = 'pending', woo_manage = 1 WHERE id = ?", (pid,))
    real, fired = orders.pull_orders, []

    async def pull(*a, **k):
        res = await real(*a, **k)
        if not fired:                                     # the customer buys right after the first pull
            fired.append(1)
            o = fake_woo.order(77, 10, 1)
            o["date_modified_gmt"] = "2999-01-01T00:00:00"
        return res
    monkeypatch.setattr(orders, "pull_orders", pull)
    run(stock.push_pending())
    assert _full(77)["status"] == "done" and _stock(pid)["stock"] == 9
    assert fake_woo.products[10]["stock_quantity"] == 9 and _stock(pid)["woo_state"] == "ok"


# ---------------------------------------------------------------- WOO-07

def test_stale_payload_does_not_undo_a_newer_state(fake_woo):
    pid = _linked()
    new = {**_order(5, qty=2), "date_modified_gmt": "2026-10-20T12:00:00"}
    orders.process_order(new)
    old = {**_order(5, qty=1), "date_modified_gmt": "2026-10-20T11:00:00"}
    assert orders.process_order(old) == "stale"
    cancelled = {**_order(5, qty=2), "status": "cancelled", "date_modified_gmt": "2026-10-20T13:00:00"}
    assert orders.process_order(cancelled) == "voided"
    assert orders.process_order({**new, "date_modified_gmt": "2026-10-20T12:00:00"}) == "stale"   # a late "processing"
    assert _full(5)["status"] == "void" and _stock(pid)["stock"] == 10


# ---------------------------------------------------------------- BUG-13

def test_a_failing_order_does_not_stop_the_others_and_is_retried(fake_woo, monkeypatch):
    _linked()
    fake_woo.add(10, "رژ لب", 10)
    fake_woo.order(81, 10, 1)
    fake_woo.order(82, 10, 1)
    real, boom = orders.process_order, [True]

    def flaky(order, **kw):
        if order["id"] == 81 and boom:
            raise RuntimeError("bad order")
        return real(order, **kw)
    monkeypatch.setattr(orders, "process_order", flaky)
    before = client.settings()["last_order_sync"]
    counts = run(orders.pull_orders())
    assert counts.get("failed") == 1 and _full(82) and not _full(81)
    assert client.settings()["last_order_sync"] != before and client.settings()["failed_orders"] == [81]   # cursor moves, id retried
    run(orders.pull_orders())
    with db.read() as con:
        n = con.execute("SELECT COUNT(*) FROM activity WHERE title LIKE '%81%'").fetchone()[0]
    assert n == 1                                                 # one warning, not one per tick
    boom.clear()
    run(orders.pull_orders())
    assert _full(81)["status"] == "done" and client.settings()["failed_orders"] == []


def test_webhook_with_a_failing_order_answers_ok(fake_woo, monkeypatch, owner):
    import json
    import hashlib
    import hmac
    import base64
    client.ensure_webhook_secret()

    def boom(order, **kw):
        raise RuntimeError("bad")
    monkeypatch.setattr(orders, "process_order", boom)
    body = json.dumps(_order(90, qty=1)).encode()
    sig = base64.b64encode(hmac.new(client.settings()["webhook_secret"].encode(), body, hashlib.sha256).digest()).decode()
    r = owner.post("/api/erp/woo/webhook", content=body, headers={"x-wc-webhook-topic": "order.created",
                                                                  "x-wc-webhook-signature": sig})
    assert r.status_code == 200


# ---------------------------------------------------------------- WOO-09

def test_failing_and_recovery_are_announced_once_and_last_success_shown(fake_woo, owner, monkeypatch):
    monkeypatch.setattr(stock, "_failing", False)
    def n():
        with db.read() as con:
            return con.execute("SELECT COUNT(*) FROM activity WHERE kind IN ('sync_error', 'sync_ok')").fetchone()[0]
    base = n()
    for _ in range(3):
        stock._health(False, "down")
    assert n() == base + 1
    stock._health(True)
    stock._health(True)
    assert n() == base + 2 and client.settings()["last_ok_at"]
    assert owner.get("/api/erp/woo").json()["settings"]["last_ok_at"]


# ---------------------------------------------------------------- WOO-10

def test_old_orders_in_a_catch_up_are_quiet(fake_woo):
    pid = _linked()
    fake_woo.add(10, "رژ لب", 10)
    fake_woo.order(91, 10, 1)                              # created 2026-10-20: long ago
    run(orders.pull_orders())
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM activity WHERE kind = 'sale'").fetchone()[0] == 0
    fresh = fake_woo.order(92, 10, 1)
    fresh["date_created"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    run(orders.pull_orders())
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM activity WHERE kind = 'sale'").fetchone()[0] == 1


# ---------------------------------------------------------------- WOO-14

def test_color_with_stock_managed_at_the_parent_is_nocount_and_shows_the_parent_stock(fake_woo):
    fake_woo.add(20, "رژ گونه", 7, type_="variable")
    fake_woo.variations[20] = {21: {"id": 21, "attributes": [{"option": "قرمز"}], "price": "1", "status": "publish",
                                    "manage_stock": "parent", "stock_quantity": None, "stock_status": "instock",
                                    "sku": "", "image": {}}}
    pid = _linked("رژ گونه", woo_id=20, variation=21)
    run(stock.refresh(full=True))
    p = _stock(pid)
    with db.read() as con:
        row = db.one(con.execute("SELECT woo_state, woo_stock FROM products WHERE id = ?", (pid,)))
    assert row["woo_state"] == "nocount" and row["woo_stock"] == 7 and p["woo_state"] == "nocount"
