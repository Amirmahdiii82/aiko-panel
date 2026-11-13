"""WooCommerce sync fixes from the audit (docs/audit/BACKLOG.md WOO-01/04/05/08/12 and WOO-E1..E6), against fake_woo."""
import asyncio
import base64
import hashlib
import hmac
import json

import pytest

from app.modules.erp import db
from app.modules.erp.site import client, orders, stock

from .conftest import H
from .test_characterize_site import _linked, _order, _sale, _stock, run


def _fill(fake, n, start=1):
    for i in range(start, start + n):
        fake.add(i, f"کالا {i}", 1)


# ---------------------------------------------------------------- WOO-01: paging without X-WP-TotalPages

def test_paging_without_the_total_pages_header_reads_every_page(fake_woo):
    _fill(fake_woo, 250)
    fake_woo.omit_total_headers = True
    report = run(stock.refresh(full=True))
    assert report["created"] == 250 and report["gone"] == 0
    assert [r.params["page"] for r in fake_woo.calls("GET", "products")] == ["1", "2", "3"]


def test_a_read_cut_short_by_the_page_limit_is_an_error_not_a_smaller_catalogue(fake_woo):
    _fill(fake_woo, 250)

    async def go():
        async with client.Woo() as woo:
            return await woo.paged("products", {}, limit_pages=2)
    with pytest.raises(client.WooError):
        run(go())


# ---------------------------------------------------------------- WOO-04: the incremental cursor

def test_only_full_and_incremental_reads_move_the_cursor(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    client._save_woo({"stock_checked_at": "2026-01-01T00:00:00+00:00"})
    run(stock.refresh(parents={10}))
    assert client.settings()["stock_checked_at"] == "2026-01-01T00:00:00+00:00"
    run(stock.refresh(changed_since="2026-01-01T00:00:00"))
    assert client.settings()["stock_checked_at"] > "2026-11"
    client._save_woo({"stock_checked_at": "2026-01-01T00:00:00+00:00"})
    run(stock.refresh(full=True))
    assert client.settings()["stock_checked_at"] > "2026-11"


# ---------------------------------------------------------------- WOO-05: trashed / deleted orders

def _hook(c, topic, payload):
    body = json.dumps(payload).encode()
    sig = base64.b64encode(hmac.new(client.settings()["webhook_secret"].encode(), body, hashlib.sha256).digest()).decode()
    return c.post("/api/erp/woo/webhook", content=body, headers={"x-wc-webhook-topic": topic, "x-wc-webhook-signature": sig})


def test_order_deleted_webhook_voids_the_sale_and_returns_the_stock(fake_woo, client):
    pid = _linked()
    orders.process_order(_order(801))
    assert _stock(pid)["stock"] == 8
    assert _hook(client, "order.deleted", {"id": 801}).status_code == 200      # WooCommerce sends only the id
    assert _sale(801)["status"] == "void" and _stock(pid)["stock"] == 10
    assert _hook(client, "order.deleted", {"id": 999}).status_code == 200      # an order the panel never had


def test_existing_installs_get_the_order_deleted_webhook(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    assert "order.deleted" in client.WEBHOOK_TOPICS
    url = "https://panel.test/api/erp/woo/webhook"
    old = [t for t in client.WEBHOOK_TOPICS if t != "order.deleted"]
    fake_woo.webhooks = [{"id": i + 1, "topic": t, "delivery_url": url} for i, t in enumerate(old)]
    client._save_woo({"webhooks_at": "2026-10-01", "webhooks_url": url})        # created by an older version
    run(stock.sync_now(url))
    assert [r.json["topic"] for r in fake_woo.calls("POST", "webhooks")] == ["order.deleted"]


def test_the_nightly_check_voids_orders_trashed_on_the_site(fake_woo):
    from app.modules.erp.site import history
    fake_woo.add(10, "رژ لب", 5)
    run(stock.refresh(full=True))
    fake_woo.order(802, 10, 1)
    run(orders.pull_orders())
    assert _sale(802)["status"] == "done"
    fake_woo.orders[-1]["status"] = "trash"
    run(history.run(None, recent_days=14))
    assert _sale(802)["status"] == "void"


# ---------------------------------------------------------------- WOO-08 / WOO-12: the worker's timers

def _real_tick(monkeypatch):
    calls = []

    async def refresh(**kw):
        calls.append(kw)
        return {}

    async def nothing(*a, **k):
        return {}
    monkeypatch.setattr(stock, "refresh", refresh)
    monkeypatch.setattr(stock, "push_pending", nothing)
    monkeypatch.setattr(stock, "write_codes", nothing)
    monkeypatch.setattr(stock, "_touched", set())
    monkeypatch.setattr(stock, "_now", lambda: 60.0)       # one minute after boot
    return calls


def test_the_first_full_comparison_is_due_right_after_start(owner, monkeypatch):
    calls = _real_tick(monkeypatch)
    monkeypatch.setattr(stock, "_timers", stock.fresh_timers())
    run(stock._tick({}))
    assert calls == [{"full": True}]


def test_a_bad_stored_pull_minutes_does_not_crash_the_tick(owner, monkeypatch):
    calls = _real_tick(monkeypatch)
    monkeypatch.setattr(stock, "_timers", {"check": 0.0, "full": 0.0, "pause": 0.0})
    monkeypatch.setattr(stock, "_now", lambda: 1000.0)
    run(stock._tick({"pull_minutes": "abc", "stock_checked_at": None}))     # default 3 min elapsed -> incremental
    assert calls == [{"changed_since": None, "full": True}]


@pytest.mark.parametrize("bad", ["abc", "0", 0, -3, 1000, 2.5, "", True, None, [3]])
def test_pull_minutes_is_validated_on_save(owner, bad):
    r = owner.put("/api/erp/woo", json={"pull_minutes": bad}, headers=H)
    assert r.status_code == 400 and r.json()["detail"]
    assert client.settings()["pull_minutes"] == 3


@pytest.mark.parametrize("good,stored", [(5, 5), ("7", 7)])
def test_pull_minutes_accepts_whole_minutes(owner, good, stored):
    assert owner.put("/api/erp/woo", json={"pull_minutes": good}, headers=H).status_code == 200
    assert client.settings()["pull_minutes"] == stored


# ---------------------------------------------------------------- WOO-E1: one HTTP client per process

def test_one_http_client_is_shared_and_ignores_environment_proxies(fake_woo, monkeypatch):
    made = []
    real = client.httpx.AsyncClient
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **kw: made.append(kw) or real(**kw))
    fake_woo.add(10, "رژ لب", 5)

    async def go():
        await stock.refresh(full=True)
        await orders.pull_orders()
        await client.close()
    run(go())
    assert len(made) == 1 and made[0]["trust_env"] is False


# ---------------------------------------------------------------- WOO-E2: backoff

def test_429_is_retried_after_the_retry_after_delay(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    fake_woo.fail("products", 429, times=2, headers={"Retry-After": "7"})
    assert run(stock.refresh(full=True))["created"] == 1
    assert fake_woo.sleeps == [7, 7]


def test_retry_after_is_bounded_and_there_is_no_sleep_after_the_last_attempt(fake_woo):
    fake_woo.fail("products", 429, times=-1, headers={"Retry-After": "86400"})
    with pytest.raises(client.WooError):
        run(stock.refresh(full=True))
    assert fake_woo.sleeps == [30, 30] and len(fake_woo.calls("GET", "products")) == 3
    fake_woo.sleeps.clear()
    fake_woo._failures.clear()
    fake_woo.fail("products", 502, times=-1)
    with pytest.raises(client.WooError):
        run(stock.refresh(full=True))
    assert len(fake_woo.sleeps) == 2                          # between the three attempts only


def test_a_client_error_is_not_retried(fake_woo):
    fake_woo.fail("products", 400, times=-1)
    with pytest.raises(client.WooError):
        run(stock.refresh(full=True))
    assert len(fake_woo.calls("GET", "products")) == 1 and fake_woo.sleeps == []


# ---------------------------------------------------------------- WOO-E3: only the fields the code reads

def test_the_order_pull_asks_for_fields_and_still_builds_the_full_sale(fake_woo):
    fake_woo.add(10, "رژ لب", 5)
    run(stock.refresh(full=True))
    fake_woo.order(803, 10, 2)
    fake_woo.orders[-1].update(payment_method_title="زرین‌پال", billing={"first_name": "مریم", "last_name": "الف", "phone": "0912",
                                                                        "address_1": "x"}, meta_data=[{"k": "v"}], tax_lines=[])
    fake_woo.requests.clear()
    run(orders.pull_orders())
    [pull] = fake_woo.calls("GET", "orders")
    assert "_fields" in pull.params and "meta_data" not in pull.params["_fields"].split(",")
    with db.read() as con:
        s = db.one(con.execute("SELECT customer_name, customer_phone, note, total, date FROM sales WHERE woo_order_id = 803"))
    assert (s["customer_name"], s["customer_phone"], s["total"], s["date"]) == ("مریم الف", "0912", 200_000, "2026-10-20")
    assert "زرین‌پال" in s["note"]


# ---------------------------------------------------------------- WOO-E4: variations, bounded concurrency

def test_variations_are_read_four_at_a_time_in_product_order(owner):
    live = peak = 0

    class Stub:
        async def paged(self, path, params=None, limit_pages=50):
            nonlocal live, peak
            if path == "products":
                return [{"id": i, "name": f"p{i}", "type": "variable"} for i in range(1, 11)]
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1
            return [{"id": int(path.split("/")[1]) * 10, "attributes": [], "stock_quantity": 1, "manage_stock": True}]
    entries = run(client.read_site(Stub()))
    assert 1 < peak <= 4
    assert [e["woo_id"] for e in entries if e["variation_id"]] == list(range(1, 11))


# ---------------------------------------------------------------- WOO-E5: the panel's own pushes

def test_product_updated_echoes_of_our_own_push_are_ignored(fake_woo, client, monkeypatch):
    fake_woo.add(10, "رژ لب", 5)
    fake_woo.add(11, "ریمل", 5)
    run(stock.refresh(full=True))
    with db.tx() as con:
        con.execute("UPDATE products SET stock = 3, woo_state = 'pending' WHERE woo_id = 10")
    assert run(stock.push_pending())["pushed"] == 1
    touched = []
    monkeypatch.setattr(stock, "touch", touched.extend)
    _hook(client, "product.updated", {"id": 10})
    _hook(client, "product.updated", {"id": 11})                             # edited on the site: read it
    assert touched == [11]
    monkeypatch.setattr(stock, "_now", lambda: 10 ** 9)            # a minute later it counts again
    _hook(client, "product.updated", {"id": 10})
    assert touched == [11, 10]


# ---------------------------------------------------------------- WOO-E6: write_codes per chunk

def test_a_failed_chunk_of_codes_does_not_stop_the_others(fake_woo):
    _fill(fake_woo, 150)
    run(stock.refresh(full=True))
    with db.tx() as con:
        con.execute("UPDATE products SET sku = 'AK' || woo_id")
    fake_woo.fail("products/batch", 500, method="POST", times=3)              # the first chunk fails every attempt
    result = run(stock.write_codes())
    assert result["written"] == 50 and len(result["errors"]) == 100
    assert len(fake_woo.calls("POST", "products/batch")) == 4
    assert sum(1 for p in fake_woo.products.values() if p["sku"]) == 50
