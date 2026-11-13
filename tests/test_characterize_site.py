"""Characterisation of the WooCommerce side: orders -> sales, hand counts, and a full pull+push cycle against fake_woo.

These pin what the code does TODAY. A line marked `# BUG-xx` / `# WOO-xx: pinned current (wrong) value` is a known
defect from docs/audit/BACKLOG.md: whoever fixes it flips that assert.
"""
import asyncio
import json
import time

import pytest

from app.modules.erp import db, ledger
from app.modules.erp.site import client, orders, stock

H = {"x-aiko": "1"}


def run(coro):
    return asyncio.run(coro)


def _linked(name="رژ لب", woo_id=10, stock_=10, cost=100_000, variation=None):
    with db.tx() as con:
        return ledger.create_product(con, {"name": name, "price": 540_000, "stock": stock_, "avg_cost": cost,
                                           "woo_id": woo_id, "woo_variation_id": variation}, None, quiet=True)


def _order(oid, qty=2, status="processing", unit=540_000, shipping="50000", refunds=(), pid=10):
    total = qty * unit + int(shipping)
    return {"id": oid, "number": str(oid), "status": status, "currency": "IRT", "date_created": "2026-10-20T10:00:00",
            "line_items": [{"product_id": pid, "variation_id": 0, "name": "رژ لب", "quantity": qty,
                            "subtotal": str(qty * unit), "total": str(qty * unit)}],
            "shipping_total": shipping, "discount_total": "0", "total": str(total), "total_tax": "0", "fee_lines": [],
            "refunds": list(refunds), "billing": {"first_name": "مریم", "last_name": "الف", "phone": "0912"},
            "payment_method_title": "زرین‌پال"}


def _sale(oid):
    with db.read() as con:
        return db.one(con.execute("""SELECT code, status, paid, subtotal, discount, shipping, total, cogs, refunded,
                                            woo_status, source, account_id FROM sales WHERE woo_order_id = ?""", (oid,)))


def _account(name):
    with db.read() as con:
        return con.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()[0]


def _stock(pid):
    with db.read() as con:
        return db.one(con.execute("SELECT stock, avg_cost, woo_state FROM products WHERE id = ?", (pid,)))


def _n_sales():
    with db.read() as con:
        return con.execute("SELECT COUNT(*) FROM sales").fetchone()[0]


def _kinds(pid):
    with db.read() as con:
        return [(r["kind"], r["qty"]) for r in con.execute("SELECT kind, qty FROM stock_moves WHERE product_id = ? ORDER BY id", (pid,))]


# ---------------------------------------------------------------- process_order

def test_new_order_becomes_a_sale_and_takes_stock(owner):
    pid = _linked()
    assert orders.process_order(_order(701)) == "created"
    assert _sale(701) == {"code": "WEB-701", "status": "done", "paid": 1, "subtotal": 1_080_000, "discount": 0,
                          "shipping": 50_000, "total": 1_130_000, "cogs": 200_000, "refunded": 0,
                          "woo_status": "processing", "source": "site", "account_id": _account("حساب درگاه سایت")}
    assert _stock(pid) == {"stock": 8, "avg_cost": 100_000.0, "woo_state": "pending"}
    assert _kinds(pid) == [("opening", 10), ("sale", -2)]


def test_the_same_order_again_changes_nothing(owner):
    pid = _linked()
    orders.process_order(_order(701))
    before = _sale(701)
    assert orders.process_order(_order(701)) == "updated"        # recognised, not duplicated
    assert _sale(701) == before and _n_sales() == 1
    assert _stock(pid)["stock"] == 8 and _kinds(pid) == [("opening", 10), ("sale", -2)]


def test_status_walk_processing_completed_cancelled_refunded(owner):
    pid = _linked()
    orders.process_order(_order(701))
    assert orders.process_order(_order(701, status="completed")) == "updated"
    assert _sale(701)["woo_status"] == "completed" and _sale(701)["paid"] == 1 and _stock(pid)["stock"] == 8

    assert orders.process_order(_order(701, status="cancelled")) == "voided"
    s = _sale(701)
    assert (s["status"], s["woo_status"], s["total"], s["cogs"]) == ("void", "cancelled", 1_130_000, 200_000)
    assert _stock(pid)["stock"] == 10 and _kinds(pid)[-1] == ("sale_void", 2)     # goods are back; the voided row keeps its cogs

    # then "refunded" on an already voided sale: only the status text moves, nothing is reversed twice
    assert orders.process_order(_order(701, status="refunded")) == "updated"
    assert (_sale(701)["status"], _sale(701)["woo_status"]) == ("void", "refunded") and _stock(pid)["stock"] == 10


def test_a_cancelled_order_that_comes_back_is_not_taken_from_stock_again(owner):
    pid = _linked()
    orders.process_order(_order(701))
    orders.process_order(_order(701, status="cancelled"))
    assert orders.process_order(_order(701, status="processing")) == "updated"
    assert _sale(701)["status"] == "void"          # WOO-02: pinned current (wrong) value (should be done again)
    assert _stock(pid)["stock"] == 10               # WOO-02: pinned current (wrong) value (site has taken 2 again -> 8)


def test_partial_refund_only_changes_the_money(owner):
    pid = _linked()
    orders.process_order(_order(702))
    assert orders.process_order(_order(702, refunds=[{"id": 9, "total": "-40000"}])) == "updated"
    s = _sale(702)
    assert (s["total"], s["refunded"], s["subtotal"], s["cogs"], s["status"]) == (1_090_000, 40_000, 1_080_000, 200_000, "done")
    assert _stock(pid)["stock"] == 8              # a money refund returns no goods (the owner restocks by hand)


def test_full_refund_status_voids_the_sale_and_restocks(owner):
    pid = _linked()
    orders.process_order(_order(703))
    assert orders.process_order(_order(703, status="refunded", refunds=[{"id": 1, "total": "-1130000"}])) == "voided"
    assert (_sale(703)["status"], _stock(pid)["stock"]) == ("void", 10)


def test_an_order_edited_on_the_site_updates_only_the_total(owner):
    pid = _linked()
    orders.process_order(_order(704, qty=1, shipping="0"))
    assert orders.process_order(_order(704, qty=2, shipping="0")) == "updated"
    s = _sale(704)
    assert s["total"] == 1_080_000                # the new total is taken ...
    assert s["subtotal"] == 540_000               # BUG-06: pinned current (wrong) value (should be 1_080_000)
    assert s["cogs"] == 100_000                   # BUG-06: pinned current (wrong) value (should be 200_000)
    assert _stock(pid)["stock"] == 9              # BUG-06: pinned current (wrong) value (should be 8)


def test_on_hold_order_is_unpaid_and_ignored_statuses_create_nothing(owner):
    _linked()
    assert orders.process_order(_order(705, status="on-hold")) == "created" and _sale(705)["paid"] == 0
    assert orders.process_order(_order(706, status="pending")) == "ignored" and _sale(706) is None
    assert orders.process_order(_order(707, status="cancelled")) == "ignored"
    assert orders.process_order({"id": None, "status": "processing"}) == "ignored"


def test_order_with_an_unknown_product_creates_one_without_cost(owner):
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0
    assert orders.process_order(_order(708, pid=99)) == "created"
    with db.read() as con:
        p = db.one(con.execute("SELECT woo_id, stock, avg_cost, site_created FROM products"))
    assert p["woo_id"] == 99 and p["avg_cost"] == 0 and p["stock"] == -2
    assert _sale(708)["cogs"] == 0                # sold with no known cost: the whole price shows as profit


# ---------------------------------------------------------------- apply_count (hand count)

def _plan(tmp_path, monkeypatch, items, panel_only=()):
    path = tmp_path / "stock_count_test.json"
    path.write_text(json.dumps({"label": "شمارش آزمایشی", "date": "2026-10-22", "panel_only": list(panel_only),
                                "items": items}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(stock, "COUNT_FILES", [path])


def _activity(kind):
    for _ in range(20):                           # the feed is written after the commit, on another thread
        with db.read() as con:
            rows = [dict(r) for r in con.execute("SELECT title, body, level FROM core.activity WHERE kind = ?", (kind,))]
        if rows:
            return rows
        time.sleep(0.05)
    return []


def test_hand_count_sets_stock_and_cost_and_reports_it(owner, tmp_path, monkeypatch):
    up = _linked("رژ لب", 10, stock_=10, cost=100_000)
    same = _linked("ریمل", 20, stock_=3, cost=50_000)
    _plan(tmp_path, monkeypatch, [{"woo_id": 10, "variation_id": None, "qty": 12, "name": "رژ لب", "cost": 150_000},
                                  {"woo_id": 20, "variation_id": None, "qty": 3, "name": "ریمل"}])
    entries = [{"woo_id": 10, "variation_id": None}, {"woo_id": 20, "variation_id": None}]
    with db.tx() as con:
        result = stock.apply_count(con, entries)
    assert result == {"label": "شمارش آزمایشی", "changed": 1, "same": 1, "costed": 1, "split": 0, "missing": [],
                      "merged": [], "retired": []}
    assert _stock(up) == {"stock": 12, "avg_cost": 150_000.0, "woo_state": "pending"}
    assert _stock(same)["stock"] == 3 and _stock(same)["avg_cost"] == 50_000.0
    assert _kinds(up) == [("opening", 10), ("adjust", 2)]
    with db.read() as con:
        assert db.get_setting("stock_counts_applied", [], con) == ["شمارش آزمایشی"]
        assert con.execute("SELECT woo_counted FROM products WHERE id = ?", (up,)).fetchone()[0] == 1
    [feed] = _activity("stock_count")
    assert feed["level"] == "success" and feed["title"] == "📋 شمارش آزمایشی ثبت شد"
    assert feed["body"] == ("۲ کالای سایت: ۱ عدد عوض شد، ۱ همان بود، قیمت خرید ۱ کالا به‌روز شد. سایت هم همین اعداد را می‌گیرد.")
    with db.tx() as con:                          # applied once
        assert stock.apply_count(con, entries) is None


def test_hand_count_message_counts_an_unchanged_panel_only_item_as_changed(owner, tmp_path, monkeypatch):
    _linked("رژ لب", 10, stock_=5)
    with db.tx() as con:
        ledger.create_product(con, {"name": "کیف", "stock": 4}, None, quiet=True)
    _plan(tmp_path, monkeypatch, [{"woo_id": 10, "variation_id": None, "qty": 5, "name": "رژ لب"}],
          panel_only=[{"name": "کیف", "qty": 4}])
    with db.tx() as con:
        result = stock.apply_count(con, [{"woo_id": 10, "variation_id": None}])
    assert result["changed"] == 1 and result["same"] == 1      # BUG-27: pinned current (wrong) value (changed should be 0)


# ---------------------------------------------------------------- sync cycle against fake_woo

def test_pull_orders_in_and_push_stock_out(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    run(stock.refresh(full=True))                              # the first full comparison since start-up
    fake_woo.order(501, 10, 1)                                 # a customer buys on the site (site stock 5 -> 4)
    run(stock.refresh(full=True))
    with db.read() as con:
        p = db.one(con.execute("SELECT id, stock, woo_state, woo_stock FROM products WHERE woo_id = 10"))
    assert (p["stock"], p["woo_state"], p["woo_stock"]) == (4, "ok", 4) and _sale(501)["total"] == 100_000
    fake_woo.requests.clear()

    with db.tx() as con:                                       # a sale typed here: stock 4 -> 2, site must follow
        ledger.create_sale(con, {"channel": "in_person", "items": [{"product_id": p["id"], "qty": 2, "unit_price": 1}]},
                           None, quiet=True)
    assert run(stock.push_pending()) == {"pushed": 1, "errors": 0}

    assert [(r.method, r.path) for r in fake_woo.requests] == [("GET", "orders"), ("POST", "products/batch")]
    pull, push = fake_woo.requests
    assert pull.params["per_page"] == "100" and pull.params["page"] == "1"
    assert pull.params["dates_are_gmt"] == "true" and pull.params["orderby"] == "date" and pull.params["order"] == "asc"
    assert pull.params["modified_after"][:2] == "20"
    assert push.json == {"update": [{"id": 10, "manage_stock": True, "stock_quantity": 2}]}
    assert push.auth.startswith("Basic ")
    assert fake_woo.products[10]["stock_quantity"] == 2


def test_a_full_read_is_paged_with_per_page_100_and_reads_each_color(fake_woo):
    for i in range(1, 151):
        fake_woo.add(i, f"کالا {i}", 1)
    fake_woo.add_variable(900, "رژ مایع", {901: ("قرمز", 4), 902: ("صورتی", 2)})
    report = run(stock.refresh(full=True))
    assert report["created"] == 152 and report["checked"] == 152     # 150 + 2 colors; the variable parent is no product
    gets = [(r.path, r.params.get("page")) for r in fake_woo.calls("GET") if r.path.startswith("products")]
    assert gets == [("products", "1"), ("products", "2"), ("products/900/variations", "1")]
    assert all(r.params["per_page"] == "100" for r in fake_woo.calls("GET", "products"))


def test_missing_total_pages_header_marks_the_rest_of_the_catalogue_gone(fake_woo):
    for i in range(1, 151):
        fake_woo.add(i, f"کالا {i}", 1)
    run(stock.refresh(full=True))
    fake_woo.omit_total_headers = True                         # a proxy strips X-WP-TotalPages
    report = run(stock.refresh(full=True))
    assert report["gone"] == 50                                # WOO-01: pinned current (wrong) value (should be 0)
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM products WHERE woo_state = 'gone'").fetchone()[0] == 50   # WOO-01


def test_a_429_is_not_retried_and_a_500_is_retried_three_times(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    fake_woo.fail("products", 429, times=5)
    with pytest.raises(client.WooError):
        run(stock.refresh(full=True))
    assert len(fake_woo.calls("GET", "products")) == 1         # WOO-E2: pinned current behaviour (no backoff on 429)
    fake_woo.requests.clear()
    fake_woo._failures.clear()
    fake_woo.fail("products", 500, times=-1)
    with pytest.raises(client.WooError) as exc:
        run(stock.refresh(full=True))
    assert len(fake_woo.calls("GET", "products")) == 3 and "500" in str(exc.value)
    fake_woo._failures.clear()
    fake_woo.fail("products", 500, times=2)                    # two failures, then it works
    assert run(stock.refresh(full=True))["created"] == 1


def test_webhooks_are_created_once_per_topic(fake_woo):
    run(client.ensure_webhooks("https://panel.test/api/erp/woo/webhook"))
    assert [r.json["topic"] for r in fake_woo.calls("POST", "webhooks")] == list(client.WEBHOOK_TOPICS)
    fake_woo.requests.clear()
    result = run(client.ensure_webhooks("https://panel.test/api/erp/woo/webhook"))
    assert result["created"] == [] and len(result["updated"]) == len(client.WEBHOOK_TOPICS)
    assert [r.method for r in fake_woo.requests] == ["GET"] + ["PUT"] * len(client.WEBHOOK_TOPICS)
