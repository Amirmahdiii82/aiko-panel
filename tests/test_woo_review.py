"""WooCommerce sync review fixes: trashed completed orders, echo marks, order backlog, TaskGroup, errored pushes, webhooks."""
import asyncio

import pytest

from app.modules.erp import db, statements
from app.modules.erp.site import client, orders, stock

from .test_characterize_site import _linked, _order, _sale, _stock, run


def _pl():
    with db.read() as con:
        rows = {r["label"]: r["amount"] for r in statements.income_statement(con, "2000-01-01", "2999-12-31")["rows"]}
    return {k: rows.get(k) for k in ("فروش کالا", "بهای تمام‌شده کالای فروش‌رفته", "کسری و ضایعات انبار", "سود (زیان) خالص")}


# ---------------------------------------------------------------- 1: a trashed completed order is not restocked

def test_trashed_completed_order_voids_the_sale_without_restocking(fake_woo):
    pid = _linked()                                            # stock 10, cost 100k
    orders.process_order(_order(901, qty=2, status="completed"))
    before = (_stock(pid)["stock"], _pl())
    assert before[0] == 8 and before[1]["کسری و ضایعات انبار"] is None
    with db.tx() as con:
        con.execute("UPDATE products SET woo_state = 'ok' WHERE id = ?", (pid,))
    assert orders.process_order({"id": 901, "status": "trash"}) == "voided"
    after = (_stock(pid), _pl())
    print("BEFORE", before, "AFTER", after)
    assert _sale(901)["status"] == "void" and after[0]["stock"] == 8 and after[0]["woo_state"] == "ok"   # nothing to push
    assert not after[1]["فروش کالا"] and not after[1]["بهای تمام‌شده کالای فروش‌رفته"]
    assert after[1]["کسری و ضایعات انبار"] == -200_000 and after[1]["سود (زیان) خالص"] == -200_000
    with db.read() as con:
        notes = [r["title"] for r in con.execute("SELECT title FROM activity WHERE title LIKE '%901%'")]
    assert len(notes) == 1 and "بدون" in notes[0]


def test_trashed_processing_order_still_restocks(fake_woo):
    pid = _linked()
    orders.process_order(_order(902, qty=2, status="processing"))
    orders.process_order({"id": 902, "status": "trash"})
    assert _stock(pid)["stock"] == 10 and _pl()["کسری و ضایعات انبار"] is None


# ---------------------------------------------------------------- 2: jobs stop before the modules close shared clients

def test_shutdown_stops_jobs_before_module_hooks(app, monkeypatch):
    from fastapi.testclient import TestClient

    from app.core import jobs, modules
    seen = []
    real_stop = jobs.stop

    async def stop():
        seen.append("jobs")
        await real_stop()

    async def hook():
        seen.append("module")
    monkeypatch.setattr(jobs, "stop", stop)
    for mod in modules.loaded.values():
        monkeypatch.setattr(mod, "shutdown", hook)
    with TestClient(app):
        pass
    assert seen[0] == "jobs" and "module" in seen


# ---------------------------------------------------------------- 3: echo marks only for what was really written

def _pending(pid):
    with db.tx() as con:
        con.execute("UPDATE products SET woo_state = 'pending', woo_manage = 1 WHERE id = ?", (pid,))


def test_only_successful_pushes_leave_an_echo_mark(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_compared", True)
    fake_woo.add(10, "رژ لب", 5)
    fake_woo.add_variable(20, "رژ گونه", {21: ("قرمز", 4)})
    ok, bad, color = _linked(), _linked("گمشده", woo_id=99), _linked("رژ گونه", woo_id=20, variation=21)
    for pid in (ok, bad, color):
        _pending(pid)
    run(stock.push_pending())
    assert stock.is_own_echo(10) and stock.is_own_echo(21) and stock.is_own_echo(20)     # the color and its parent
    assert not stock.is_own_echo(99)


def test_a_failed_chunk_leaves_no_echo_mark(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_compared", True)
    fake_woo.add(10, "رژ لب", 5)
    _pending(_linked())
    fake_woo.fail(r"products/batch", 500, method="POST", times=-1)
    run(stock.push_pending())
    assert not stock.is_own_echo(10)


# ---------------------------------------------------------------- 4: a big order backlog is worked off page by page

def test_order_backlog_advances_the_cursor_page_by_page(fake_woo, monkeypatch):
    from datetime import datetime, timedelta
    _linked(stock_=1000)
    fake_woo.add(10, "رژ لب", 1000)
    base = datetime(2026, 10, 1)
    for i in range(1, 151):
        fake_woo.order(i, 10, 1)["date_modified_gmt"] = (base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S")
    client._save_woo({"last_order_sync": "2026-09-30T00:00:00+00:00"})
    monkeypatch.setattr(orders, "PULL_PAGES", 1)
    run(orders.pull_orders())
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 100
    assert client.settings()["last_order_sync"].startswith("2026-10-05T04:00:00")      # order 100: progress is kept
    run(orders.pull_orders())
    with db.read() as con:
        assert con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 150


# ---------------------------------------------------------------- 5: one failed variation read stops the others

def test_a_failed_variation_read_cancels_the_rest(fake_woo, monkeypatch):
    for i in range(3):
        fake_woo.add_variable(100 + i, f"کالا {i}", {1000 + i: ("الف", 3)})
    finished = []

    async def paged(self, path, params=None, limit_pages=50):
        if path == "products":
            return list(fake_woo.products.values())
        if path.startswith("products/100/"):
            raise client.WooError("boom")
        await asyncio.sleep(0.2)               # a slow read that must not outlive the failure
        finished.append(path)
        return []
    monkeypatch.setattr(client.Woo, "paged", paged)

    async def go():
        async with client.Woo() as woo:
            await client.read_site(woo)
        await asyncio.sleep(0.3)
    with pytest.raises(client.WooError):
        run(go())
    assert finished == []


# ---------------------------------------------------------------- 6: errored pushes are retried, not called manual edits

def _errored(pid):
    with db.tx() as con:
        con.execute("UPDATE products SET woo_state = 'error', woo_error = 'x', woo_manage = 1 WHERE id = ?", (pid,))


def test_errored_products_are_retried_once_per_compare(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_compared", True)
    monkeypatch.setattr(stock, "_retry_errors", True)
    fake_woo.add(10, "رژ لب", 5)
    pid = _linked()
    _errored(pid)
    assert run(stock.push_pending()) == {"pushed": 1, "errors": 0}
    assert fake_woo.products[10]["stock_quantity"] == 10 and _stock(pid)["woo_state"] == "ok"
    _errored(pid)
    fake_woo.fail(r"products/batch", 500, method="POST", times=-1)
    assert run(stock.push_pending()) == {"pushed": 0, "errors": 0}            # no hot loop: waits for the next compare
    run(stock.refresh(full=True))
    assert stock._retry_errors


def test_compare_does_not_call_an_errored_product_a_manual_site_edit(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    pid = _linked()
    _errored(pid)
    report = run(stock.refresh(full=True))
    assert report["corrected"] == [] and _stock(pid)["woo_state"] == "pending"


# ---------------------------------------------------------------- 7: the worker keeps the webhooks alive

URL = "https://panel.test/api/erp/woo/webhook"


def test_worker_ensures_webhooks_at_start_and_then_daily(fake_woo, monkeypatch):
    monkeypatch.setattr(stock, "_timers", stock.fresh_timers())
    monkeypatch.setattr(stock, "_now", lambda: 1000.0)
    client._save_woo({"webhooks_url": URL, "webhooks_at": "2026-10-01", "webhooks_topics": list(client.WEBHOOK_TOPICS)})
    fake_woo.webhooks = [{"id": i + 1, "topic": t, "delivery_url": URL, "status": "disabled" if t == "order.updated" else "active"}
                         for i, t in enumerate(client.WEBHOOK_TOPICS)]
    run(stock._hooks_tick())
    assert {w["topic"]: w["status"] for w in fake_woo.webhooks}["order.updated"] == "active"      # re-activated
    assert set(client.settings()["webhooks_status"].values()) == {"active"}
    n = len(fake_woo.requests)
    run(stock._hooks_tick())
    assert len(fake_woo.requests) == n                                                              # not again the same day
    monkeypatch.setattr(stock, "_now", lambda: 1000.0 + 25 * 3600)
    run(stock._hooks_tick())
    assert len(fake_woo.requests) > n


def test_site_status_reports_a_failed_webhook_check(fake_woo, owner, monkeypatch):
    monkeypatch.setattr(stock, "_timers", stock.fresh_timers())
    client._save_woo({"webhooks_url": URL, "webhooks_at": "2026-10-01"})
    fake_woo.fail(r"webhooks", 403, times=-1)
    run(stock._hooks_tick())
    assert owner.get("/api/erp/woo").json()["settings"]["webhooks_error"]
