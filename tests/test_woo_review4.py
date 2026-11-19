"""Woo review 4: delete webhook asks the site, per-id retry, date-mode cursor, dropped failures, one full sync, woo_lines."""
import threading


from app.modules.erp import db
from app.modules.erp.site import client, history, orders

from .test_characterize_site import _linked, _order, _sale, run
from .test_woo_fixes import _hook
from .test_woo_orders_followup import _full


def _count(sql):
    with db.read() as con:
        return con.execute(sql).fetchone()[0]


def _site_order(fake, oid, status, modified, **kw):
    fake.orders.append({**_order(oid, **kw), "status": status, "date_modified_gmt": modified})


# 1 ------------------------------------------------------------------
def test_deleted_webhook_live_order_is_processed_not_voided(fake_woo, client):
    _linked()
    orders.process_order({**_order(5, qty=1), "date_modified_gmt": "2026-10-20T10:00:00"})
    orders.process_order({**_order(5, qty=1), "status": "trash", "date_modified_gmt": "2026-10-20T10:00:30"})
    assert _sale(5)["status"] == "void"
    _site_order(fake_woo, 5, "processing", "2026-10-20T10:01:00", qty=1)      # restored; the delete arrives late
    assert _hook(client, "order.deleted", {"id": 5}).status_code == 200
    assert _sale(5)["status"] == "done"


def test_deleted_webhook_404_voids_and_stamps_now(fake_woo, client):
    _linked()
    orders.process_order({**_order(5, qty=1), "date_modified_gmt": "2026-10-20T10:00:00"})
    _hook(client, "order.deleted", {"id": 5})
    assert _sale(5)["status"] == "void" and _full(5)["woo_modified"] > "2026-11"


def test_deleted_webhook_trashed_order_stamps_its_own_time(fake_woo, client):
    _linked()
    orders.process_order({**_order(5, qty=1), "date_modified_gmt": "2026-10-20T10:00:00"})
    _site_order(fake_woo, 5, "trash", "2026-10-20T10:02:00", qty=1)
    _hook(client, "order.deleted", {"id": 5})
    assert _sale(5)["status"] == "void" and _full(5)["woo_modified"] == "2026-10-20T10:02:00"


def test_deleted_webhook_network_error_skips(fake_woo, client):
    _linked()
    orders.process_order({**_order(5, qty=1), "date_modified_gmt": "2026-10-20T10:00:00"})
    fake_woo.fail(r"orders/5", 500, times=-1)
    assert _hook(client, "order.deleted", {"id": 5}).status_code == 200
    assert _sale(5)["status"] == "done" and _full(5)["woo_modified"] == "2026-10-20T10:00:00"


# 2 ------------------------------------------------------------------
def test_one_failing_retry_does_not_stop_the_pull(fake_woo):
    _linked()
    fake_woo.add(10, "رژ لب", 10)
    fake_woo.order(82, 10, 1)["date_modified_gmt"] = "2026-10-20T10:00:00"
    client._save_woo({"failed_orders": [81, 999, 82], "last_order_sync": "2026-10-01T00:00:00+00:00"})
    fake_woo.fail(r"orders/81", 500, times=-1)
    run(orders.pull_orders())
    assert client.settings()["failed_orders"] == [81] and _full(82)["status"] == "done"
    assert fake_woo.calls("GET", r"orders")


# 3 ------------------------------------------------------------------
def test_date_mode_saves_the_cursor_when_the_run_is_cut_short(fake_woo, monkeypatch):
    monkeypatch.setattr(orders, "_orderby", "date")
    monkeypatch.setattr(orders, "PULL_PAGES", 1)
    _linked()
    fake_woo.add(10, "رژ لب", 1000)
    for i in range(1, 151):
        fake_woo.order(i, 10, 1)["date_modified_gmt"] = f"2026-10-20T{10 + i // 60:02d}:{i % 60:02d}:00"
    client._save_woo({"last_order_sync": "2026-10-01T00:00:00+00:00"})
    run(orders.pull_orders())
    assert client.settings()["last_order_sync"] == "2026-10-20T11:40:00+00:00"      # order 100


# 4 ------------------------------------------------------------------
def test_dropped_failed_ids_are_reported_once(fake_woo, monkeypatch):
    monkeypatch.setattr(orders, "FAILED_KEEP", 2)
    _linked()
    fake_woo.add(10, "رژ لب", 10)
    for i in (81, 82, 83):
        fake_woo.order(i, 10, 1)["date_modified_gmt"] = "2026-10-20T10:00:00"
    real = orders.process_order

    def boom(order, **kw):
        raise RuntimeError("bad")
    monkeypatch.setattr(orders, "process_order", boom)
    client._save_woo({"last_order_sync": "2026-10-01T00:00:00+00:00"})
    run(orders.pull_orders())
    monkeypatch.setattr(orders, "process_order", real)
    assert client.settings()["failed_orders"] == [82, 83]
    sql = "SELECT COUNT(*) FROM activity WHERE title LIKE '%دیگر تلاش نمی%' AND body LIKE '%81%'"
    assert _count(sql) == 1


# 5 ------------------------------------------------------------------
def test_full_sync_cannot_start_twice_from_two_threads(fake_woo, monkeypatch):
    spawned = []
    monkeypatch.setattr(history.jobs, "spawn", lambda coro, name: (coro.close(), spawned.append(1)))
    real = client.configured

    def slow(*a):
        threading.Event().wait(0.1)           # widens the check-then-set window
        return real(*a)
    monkeypatch.setattr(client, "configured", slow)
    errors = []

    def go():
        try:
            history.start(recent_days=1)
        except client.WooError as exc:
            errors.append(exc)
    threads = [threading.Thread(target=go) for _ in range(2)]
    try:
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(spawned) == 1 and len(errors) == 1
    finally:
        history._queued = False


# 6 ------------------------------------------------------------------
def test_unapplied_edit_keeps_the_old_signature(fake_woo, monkeypatch):
    _linked()
    orders.process_order(_order(1, qty=1))
    before = _full(1)["woo_lines"]
    with monkeypatch.context() as m:
        m.setattr(orders, "_items", lambda *a: ([], 0))
        orders.process_order(_order(1, qty=2))
    assert _full(1)["woo_lines"] == before
    orders.process_order(_order(1, qty=2))
    assert _full(1)["woo_lines"] != before
