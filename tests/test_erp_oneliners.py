"""One-line ERP bugs from the backlog: BUG-04/05/11/12/14/16/17/18/26/28."""
import pytest

from app.modules.erp import db, ledger

from .conftest import H, as_user, make_user
from .test_valuation import _product


def _p(owner):
    with db.tx() as con:
        return _product(con, stock=20, avg_cost=100_000)


def test_bug04_woo_options_save_ignores_connection_fields(owner):
    owner.put("/api/erp/woo", json={"url": "https://evil", "key": "k", "secret": "s", "pull_minutes": 10}, headers=H)
    from app.modules.erp.site import client
    assert "evil" not in str(client.settings().get("url") or "")


def test_bug05_seller_cannot_set_cost_fees_source(owner):
    pid = _p(owner)
    make_user(owner, "sara", {"erp": "seller"})
    as_user(owner, "sara")
    r = owner.post("/api/erp/sales", json={"channel": "in_person", "fees": -999, "refunded": 5, "source": "site", "unit_cost": 1,
                                           "items": [{"product_id": pid, "qty": 1, "unit_price": 250_000, "unit_cost": 1}]}, headers=H)
    assert r.status_code == 200, r.text
    with db.read() as con:
        s = con.execute("SELECT fees, refunded, source, cogs FROM sales").fetchone()
    assert tuple(s) == (0, 0, "manual", 100_000)


def test_bug11_reserved_code_prefix_rejected(owner):
    pid = _p(owner)
    r = owner.post("/api/erp/sales", json={"code": "S-77", "items": [{"product_id": pid, "qty": 1, "unit_price": 1000}]}, headers=H)
    assert r.status_code == 400
    r = owner.post("/api/erp/sales", json={"code": "ab-1", "items": [{"product_id": pid, "qty": 1, "unit_price": 1000}]}, headers=H)
    assert r.status_code == 200


@pytest.mark.parametrize("bad", ["20251101", "2025-11-1x"])
def test_bug12_non_canonical_dates_rejected(bad):
    with pytest.raises(ledger.LedgerError):
        ledger._date(bad)
    assert ledger._date("2025-11-01T10:00") == "2025-11-01"


def test_bug14_channel_accounts_shape(owner):
    for bad in ([1], {"x": "a"}, "s"):
        assert owner.put("/api/erp/settings/channel_accounts", json=bad, headers=H).status_code == 400
    assert owner.put("/api/erp/settings/channel_accounts", json={"instagram": 1, "website": None}, headers=H).status_code == 200


def test_bug16_delete_missing_capital_and_transfer_is_404(owner):
    assert owner.delete("/api/erp/capital/999", headers=H).status_code == 404
    assert owner.delete("/api/erp/transfers/999", headers=H).status_code == 404


def test_bug17_changing_the_seller_moves_the_commission(owner):
    pid = _p(owner)
    a = make_user(owner, "sara", {"erp": "seller"}, profile={"erp": {"commission_pct": 10}})
    b = make_user(owner, "neda", {"erp": "seller"}, profile={"erp": {"commission_pct": 20}})
    with db.tx() as con:
        sid = ledger.create_sale(con, {"seller_id": a, "items": [{"product_id": pid, "qty": 1, "unit_price": 1_000_000}]}, None, quiet=True)
        ledger.update_sale(con, sid, {"seller_id": b}, {"id": None, "name": "x"})
        s = con.execute("SELECT commission, code FROM sales WHERE id = ?", (sid,)).fetchone()
        e = con.execute("SELECT amount, description FROM expenses WHERE sale_id = ?", (sid,)).fetchone()
    print("BUG17 after", tuple(s), tuple(e))
    assert s["commission"] == 200_000 and e["amount"] == 200_000 and "Neda" in e["description"] and s["code"] in e["description"]


def test_bug18_seller_30_day_total_counts_every_sale(owner):
    pid = _p(owner)
    make_user(owner, "sara", {"erp": "seller"})
    as_user(owner, "sara")
    for _ in range(32):
        owner.post("/api/erp/sales", headers=H,
                   json={"channel": "in_person", "items": [{"product_id": pid, "qty": 0 + 1, "unit_price": 1000}]})
    home = owner.get("/api/home").json()["erp"]
    assert len(home["sales"]) == 30 and home["month_total"] == 32_000


def test_bug28_partner_by_id_route_is_gone(owner):
    assert owner.put("/api/erp/partners/1", json={"share": 50}, headers=H).status_code in (404, 405)
