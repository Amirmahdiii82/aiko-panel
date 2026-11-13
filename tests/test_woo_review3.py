"""Woo review 3: health flapping, re-mapping, error notices, failed-order retry, quiet/old, delete stamp, paging."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.modules.erp import db, ledger
from app.modules.erp.site import client, orders, stock

from .test_characterize_site import _linked, _order, _stock, run
from .test_woo_orders_followup import _full, _lines


def _count(sql):
    with db.read() as con:
        return con.execute(sql).fetchone()[0]


# 1 ------------------------------------------------------------------
def test_health_needs_a_real_answer_from_the_site(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_failing", True)
    monkeypatch.setattr(stock, "_timers", {**stock._timers, "pause": 0})
    seen = []
    monkeypatch.setattr(stock, "_health", lambda ok, d="": seen.append(ok))

    async def quiet_tick(s):                       # a tick that never contacted the site
        return None

    async def no_hooks():
        return None
    monkeypatch.setattr(stock, "_tick", quiet_tick)
    monkeypatch.setattr(stock, "_hooks_tick", no_hooks)

    async def once():
        task = asyncio.create_task(stock.worker())
        stock.wake()
        await asyncio.sleep(2.5)
        task.cancel()
    run(once())
    assert seen == []

    async def request():
        before = client.good_responses
        await client.Woo().request("GET", "products")
        return client.good_responses - before
    assert run(request()) == 1


# 2 ------------------------------------------------------------------
def test_plain_status_change_after_a_product_split_does_not_move_stock(fake_woo):
    pid = _linked()
    orders.process_order(_order(1, qty=2))
    other = _linked("دیگری", woo_id=77)
    with db.tx() as con:                           # the line is now another panel product (a split/merge)
        con.execute("UPDATE products SET woo_id = NULL WHERE id = ?", (pid,))
        con.execute("UPDATE products SET woo_id = 10 WHERE id = ?", (other,))
    before = (_stock(pid)["stock"], _stock(other)["stock"], _lines(1), _count("SELECT COUNT(*) FROM activity"))
    assert orders.process_order({**_order(1, qty=2), "status": "completed"}) == "updated"
    after = (_stock(pid)["stock"], _stock(other)["stock"], _lines(1), _count("SELECT COUNT(*) FROM activity"))
    print("BEFORE", before, "AFTER", after)
    assert before == after and _full(1)["woo_status"] == "completed"
    assert orders.process_order(_order(1, qty=3)) == "updated"       # a real edit still rebuilds
    assert _stock(other)["stock"] == 7


# 3 ------------------------------------------------------------------
def test_failing_push_is_announced_once(fake_woo):
    pid = _linked()
    fake_woo.add(10, "رژ لب", 10)
    run(stock.refresh(full=True))
    with db.tx() as con:
        con.execute("UPDATE products SET stock = 4, woo_state = 'pending' WHERE id = ?", (pid,))
    fake_woo.fail(r"products/batch", 500, method="POST", times=-1)
    sql = "SELECT COUNT(*) FROM activity WHERE kind = 'sync_error'"
    base = _count(sql)
    run(stock.push_pending())
    assert _stock(pid)["woo_state"] == "error" and _count(sql) == base + 1
    stock._retry_errors = True
    run(stock.push_pending())
    assert _count(sql) == base + 1


# 4 ------------------------------------------------------------------
def test_failed_order_is_retried_by_id_and_cursor_moves(fake_woo, monkeypatch):
    _linked()
    fake_woo.add(10, "رژ لب", 10)
    fake_woo.order(81, 10, 1)["date_modified_gmt"] = "2026-10-20T10:00:00"
    real, boom = orders.process_order, [True]

    def flaky(order, **kw):
        if order["id"] == 81 and boom:
            raise RuntimeError("bad")
        return real(order, **kw)
    monkeypatch.setattr(orders, "process_order", flaky)
    run(orders.pull_orders())
    assert client.settings()["failed_orders"] == [81] and client.settings()["last_order_sync"] > "2026-11"
    fake_woo.requests.clear()
    boom.clear()
    run(orders.pull_orders())
    assert [r.path for r in fake_woo.calls("GET", r"orders/81")] and _full(81)["status"] == "done"
    assert client.settings()["failed_orders"] == []
    client._save_woo({"failed_orders": [999]})
    run(orders.pull_orders())                      # 404: dropped
    assert client.settings()["failed_orders"] == []


# 5 ------------------------------------------------------------------
def test_old_is_decided_by_the_change_time():
    now = datetime.now(timezone.utc)
    f = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S")
    old_order_fresh_change = {"date_created": f(now - timedelta(days=3)), "date_modified_gmt": f(now - timedelta(minutes=5))}
    fresh_order_old_change = {"date_created": f(now), "date_modified_gmt": f(now - timedelta(hours=7))}
    assert not orders._is_old(old_order_fresh_change) and orders._is_old(fresh_order_old_change)


# 6 ------------------------------------------------------------------
def test_delete_stamps_the_time_so_a_late_update_cannot_revive(fake_woo):
    pid = _linked()
    base = {**_order(5, qty=1), "date_modified_gmt": "2026-10-20T10:00:00"}
    orders.process_order(base)
    gone = {k: v for k, v in _order(5, qty=1).items() if k != "line_items"} | {"status": "trash"}
    assert orders.process_order(gone) == "voided" and _stock(pid)["stock"] == 10
    assert _full(5)["woo_modified"] > "2026-11"
    assert orders.process_order(base) == "stale" and _full(5)["status"] == "void"


# 7 ------------------------------------------------------------------
def test_orderby_rejected_falls_back_to_date_once(fake_woo, monkeypatch):
    monkeypatch.setattr(orders, "_orderby", "modified")
    _linked()
    fake_woo.add(10, "رژ لب", 10)
    fake_woo.order(1, 10, 1)
    fake_woo.fail(r"orders", 400, body={"code": "rest_invalid_param", "message": "Invalid parameter(s): orderby"})
    run(orders.pull_orders())
    gets = fake_woo.calls("GET", "orders")
    assert [g.params["orderby"] for g in gets] == ["modified", "date"] and orders._orderby == "date"
    run(orders.pull_orders())
    assert fake_woo.calls("GET", "orders")[-1].params["orderby"] == "date" and _full(1)


def test_backlog_reads_page_one_with_a_moving_window_and_survives_one_timestamp(fake_woo, monkeypatch):
    monkeypatch.setattr(orders, "_orderby", "modified")
    _linked(stock_=1000)
    fake_woo.add(10, "رژ لب", 1000)
    base = datetime(2026, 10, 1)
    for i in range(1, 251):                         # 150 distinct times, then 100 sharing one second
        fake_woo.order(i, 10, 1)["date_modified_gmt"] = (base + timedelta(hours=min(i, 150))).strftime("%Y-%m-%dT%H:%M:%S")
    client._save_woo({"last_order_sync": "2026-09-30T00:00:00+00:00"})
    run(orders.pull_orders())
    assert _count("SELECT COUNT(*) FROM sales") == 250
    pages = [g.params["page"] for g in fake_woo.calls("GET", "orders")]
    assert pages.count("1") >= 2 and len(pages) < 12          # moved the window, did not loop forever


# 8 ------------------------------------------------------------------
def test_total_pages_header_is_read_case_insensitively(fake_woo):
    r = httpx.Response(200, json=[], headers={"x-wp-totalpages": "3"})
    assert int(r.headers["X-WP-TotalPages"]) == 3 and int(r.headers["x-wp-totalpages"]) == 3
