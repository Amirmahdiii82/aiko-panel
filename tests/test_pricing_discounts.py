"""Tests for comparative anchor discounts (calculation, outlier filtering, safety, simple/variable WC sync, revert)."""
import asyncio

import pytest

from app.modules.pricing import db, discounts
from tests.conftest import H


def _seed_product(pid: int, name: str, price: int, regular: int | None = None, *,
                  in_stock: int = 1, sku: str = ""):
    ts = db.now_iso()
    with db.tx() as c:
        c.execute(
            """INSERT OR REPLACE INTO products(id, name, sku, price, regular_price, in_stock, active, tracked, updated_at)
               VALUES(?, ?, ?, ?, ?, ?, 1, 1, ?)""",
            (pid, name, sku or None, price, regular or price, in_stock, ts),
        )


def _seed_offer(pid: int, site: str, ext_id: str, price: int, *, status: str = "auto", in_stock: int = 1):
    ts = db.now_iso()
    with db.tx() as c:
        c.execute(
            """INSERT OR REPLACE INTO offers(product_id, site, external_id, url, title, status, price, regular_price,
                   in_stock, first_seen, last_seen, last_crawl_id)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (pid, site, ext_id, f"https://{site}.ir/p/{ext_id}", "محصول تست", status, price, price, in_stock, ts, ts),
        )


class _MockWoo:
    """In-memory WooCommerce client for testing simple + variable discount sync and revert."""

    def __init__(self, products: dict[int, dict], variations: dict[int, list[dict]] | None = None, currency: str = "IRT"):
        self.products = products
        self.variations = variations or {}
        self.currency = currency
        self.product_updates: list[dict] = []
        self.variation_updates: list[tuple[int, list[dict]]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_product(self, pid: int) -> dict:
        return dict(self.products[pid])

    async def get_variations(self, pid: int) -> list[dict]:
        return [dict(v) for v in self.variations.get(pid, [])]

    async def batch_products(self, updates: list[dict]) -> dict[int, dict]:
        self.product_updates.extend(updates)
        res = {}
        for u in updates:
            pid = int(u["id"])
            self.products[pid]["regular_price"] = u["regular_price"]
            self.products[pid]["sale_price"] = u["sale_price"]
            self.products[pid]["on_sale"] = bool(u["sale_price"])
            self.products[pid]["price"] = u["sale_price"] or u["regular_price"]
            res[pid] = {"id": pid}
        return res

    async def batch_variations(self, pid: int, updates: list[dict]) -> dict[int, dict]:
        self.variation_updates.append((pid, list(updates)))
        res = {}
        by_id = {int(v["id"]): v for v in self.variations.get(pid, [])}
        for u in updates:
            vid = int(u["id"])
            by_id[vid]["regular_price"] = u["regular_price"]
            by_id[vid]["sale_price"] = u["sale_price"]
            by_id[vid]["on_sale"] = bool(u["sale_price"])
            by_id[vid]["price"] = u["sale_price"] or u["regular_price"]
            res[vid] = {"id": vid}
        return res


def test_pick_anchor_filters_outliers_and_respects_bounds():
    cfg = {**discounts.DEFAULT_SETTINGS}  # 5%..50%, round 1000

    # Normal market + one unrealistic outlier (950k when median is 580k -> fence 841k)
    offers = [
        {"site": "khanoumi", "price": 520_000, "url": "https://khanoumi.ir/1"},
        {"site": "digikala", "price": 580_000, "url": "https://digikala.com/1"},
        {"site": "rojashop", "price": 649_400, "url": "https://rojashop.com/1"},
        {"site": "basalam", "price": 950_000, "url": "https://basalam.com/1"},
    ]
    anchor, reason, outliers = discounts.pick_anchor(500_000, offers, cfg)
    assert reason == "ok"
    assert outliers == 1
    assert anchor is not None
    assert anchor["regular_price"] == 649_000
    assert anchor["sale_price"] == 500_000
    assert anchor["source_site"] == "rojashop"
    assert anchor["discount_pct"] == pytest.approx(23.0, abs=0.2)

    # Single offer > 50% discount is rejected as outlier
    anchor2, reason2, outliers2 = discounts.pick_anchor(500_000, [{"site": "digikala", "price": 1_200_000}], cfg)
    assert anchor2 is None
    assert reason2 == "only_outliers"
    assert outliers2 == 1

    # Offer only 2% higher is rejected as below_min_discount
    anchor3, reason3, _ = discounts.pick_anchor(500_000, [{"site": "digikala", "price": 510_000}], cfg)
    assert anchor3 is None
    assert reason3 == "below_min_discount"


def test_preview_classifies_manual_sales_packs_and_eligible(owner):
    _seed_product(101, "رژ لب کیکو", 500_000)
    _seed_offer(101, "khanoumi", "k1", 650_000)

    # Already has a manual sale on site -> must be protected
    _seed_product(102, "کرم پودر دستی", 400_000, regular=520_000)
    _seed_offer(102, "khanoumi", "k2", 600_000)

    # Aiko pack -> excluded by default
    _seed_product(608, "پک انتخابی ۱", 900_000, sku="AIKO-SEL-01")
    _seed_offer(608, "khanoumi", "k3", 1_100_000)

    # No competitor higher than us -> skip
    _seed_product(103, "ریمل ارزان‌تر در رقیب", 500_000)
    _seed_offer(103, "digikala", "d1", 450_000)

    res = discounts.preview()
    by_id = {it["id"]: it for it in res["items"]}
    assert by_id[101]["status"] == "apply"
    assert by_id[101]["target"]["regular_price"] == 650_000
    assert by_id[102]["status"] == "manual_sale"
    assert by_id[608]["status"] == "excluded"
    assert by_id[103]["status"] == "skip"
    assert res["summary"]["pending_changes"] == 1
    assert res["summary"]["manual_sale"] == 1


def test_apply_and_revert_simple_and_variable_products_safely(owner):
    # Simple product 201
    _seed_product(201, "سرم نیاسینامید", 500_000)
    _seed_offer(201, "khanoumi", "k201", 680_000)

    # Variable product 202 with 3 shades at different prices (500k, 580k, 700k)
    _seed_product(202, "تینت لب چندرنگ", 500_000)
    _seed_offer(202, "rojashop", "r202", 650_000)

    # Live WooCommerce state: product 201 simple, product 202 variable (3 shades, shade 2024 has a manual sale!)
    woo = _MockWoo(
        products={
            201: {"id": 201, "type": "simple", "price": "500000", "regular_price": "500000", "sale_price": "", "on_sale": False},
            202: {"id": 202, "type": "variable", "price": "500000", "regular_price": "", "sale_price": "", "on_sale": False},
        },
        variations={
            202: [
                {"id": 2021, "status": "publish", "price": "500000", "regular_price": "500000", "sale_price": "", "on_sale": False},
                {"id": 2022, "status": "publish", "price": "580000", "regular_price": "580000", "sale_price": "", "on_sale": False},
                {"id": 2023, "status": "publish", "price": "700000", "regular_price": "700000", "sale_price": "", "on_sale": False},
                {"id": 2024, "status": "publish", "price": "450000", "regular_price": "550000", "sale_price": "450000", "on_sale": True},
            ],
        },
    )

    stats = asyncio.run(discounts.apply_discounts(client_factory=lambda: woo))
    assert stats["applied"] == 2
    assert stats["skipped_manual"] == 1
    assert not stats["errors"]

    # Simple product 201: regular=680k, sale=500k
    assert woo.products[201]["regular_price"] == "680000"
    assert woo.products[201]["sale_price"] == "500000"

    # Variable product 202:
    # - 2021 (500k) -> regular 650k, sale 500k
    # - 2022 (580k) -> regular 650k, sale 580k (~10.8% off)
    # - 2023 (700k) -> untouched (higher than 650k)
    # - 2024 (manual sale 550k->450k) -> untouched!
    v_by_id = {v["id"]: v for v in woo.variations[202]}
    assert v_by_id[2021]["regular_price"] == "650000" and v_by_id[2021]["sale_price"] == "500000"
    assert v_by_id[2022]["regular_price"] == "650000" and v_by_id[2022]["sale_price"] == "580000"
    assert v_by_id[2023]["regular_price"] == "700000" and v_by_id[2023]["sale_price"] == ""
    assert v_by_id[2024]["regular_price"] == "550000" and v_by_id[2024]["sale_price"] == "450000"

    # Owner manually changes product 201's sale_price in wp-admin from 500k -> 540k
    woo.products[201]["sale_price"] = "540000"
    woo.products[201]["price"] = "540000"

    # Revert all: must preserve live 540k on 201 (never revert to stale 500k!) and restore 2021/2022 while leaving 2024 untouched
    rev = asyncio.run(discounts.revert_discounts(client_factory=lambda: woo))
    assert rev["restored"] == 2
    assert woo.products[201]["regular_price"] == "540000" and woo.products[201]["sale_price"] == ""
    assert v_by_id[2021]["regular_price"] == "500000" and v_by_id[2021]["sale_price"] == ""
    assert v_by_id[2022]["regular_price"] == "580000" and v_by_id[2022]["sale_price"] == ""
    assert v_by_id[2024]["regular_price"] == "550000" and v_by_id[2024]["sale_price"] == "450000"
    assert db.q("SELECT * FROM discount_state") == []


def test_discount_api_endpoints(owner):
    _seed_product(301, "بالم لب", 300_000)
    _seed_offer(301, "digikala", "d301", 400_000)

    r = owner.get("/api/pricing/discounts")
    assert r.status_code == 200
    body = r.json()
    assert body["settings"]["min_discount_pct"] == 5.0
    assert body["settings"]["max_discount_pct"] == 50.0
    assert body["summary"]["apply"] == 1

    # Update settings
    r2 = owner.put("/api/pricing/discounts/settings", json={"min_discount_pct": 10, "max_discount_pct": 40, "auto_sync": True}, headers=H)
    assert r2.status_code == 200
    assert r2.json()["settings"]["auto_sync"] is True

    # Invalid settings (min >= max) -> 400
    r3 = owner.put("/api/pricing/discounts/settings", json={"min_discount_pct": 45, "max_discount_pct": 40}, headers=H)
    assert r3.status_code == 400

    # Exclude product -> moves to excluded
    r4 = owner.post("/api/pricing/discounts/products/301/exclude", json={"excluded": True}, headers=H)
    assert r4.status_code == 200
    assert owner.get("/api/pricing/discounts").json()["summary"]["excluded"] == 1


def test_woo_client_uses_iran_proxy_env(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def aclose(self):
            pass

    monkeypatch.setenv("IRAN_PROXY_URL", "http://iran-proxy:1081")
    monkeypatch.setattr(discounts.httpx, "AsyncClient", FakeClient)

    async def _run():
        async with discounts._WooClient({"url": "https://aikocosmetics.ir", "key": "ck", "secret": "cs", "query_auth": False}):
            pass

    asyncio.run(_run())
    assert captured["proxy"] == "http://iran-proxy:1081"
    assert captured["trust_env"] is False
