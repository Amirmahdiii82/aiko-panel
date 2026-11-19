"""Valuation review 2: V1 NULL-cost adjust in the series, V2 merge keeps the target's cost, V3 net shrinkage."""
from app.modules.erp import db, ledger, reports, statements

from .test_valuation import OWNER, _avg, _product


def test_v1_monthly_series_ignores_a_negative_adjust_without_cost(owner):
    with db.tx() as con:
        a = _product(con, stock=3, avg_cost=10_000)
        ledger.add_move(con, a, -3, "adjust", offset=True)                  # NULL unit_cost
    with db.read() as con:
        assert reports.monthly_series(con, "2000-01-01", "2100-01-01") is not None


def test_v2_merge_does_not_carry_the_source_hand_cost(owner):
    with db.tx() as con:
        t = _product(con, "t", stock=10, avg_cost=100_000)
        s = _product(con, "s", stock=0)
        ledger.create_purchase(con, {"items": [{"product_id": s, "qty": 10, "unit_cost": 100_000}]}, None, quiet=True)
        ledger.set_cost(con, s, 60_000, "x")
        ledger.merge_products(con, s, t, OWNER, quiet=True)
    print("V2 avg after merge", _avg(t))
    assert _avg(t) == 100_000


def test_v3_shrinkage_is_net_of_a_correction(owner):
    with db.tx() as con:
        bank = con.execute("SELECT id FROM accounts WHERE kind = 'shop' ORDER BY id LIMIT 1").fetchone()[0]
        a = _product(con)
        ledger.create_purchase(con, {"date": "2026-10-02", "account_id": bank,
                                     "items": [{"product_id": a, "qty": 10, "unit_cost": 100_000}]}, None, quiet=True)
        ledger.adjust_stock(con, a, delta=-5, reason="اشتباه", user=OWNER, date="2026-10-04")
        ledger.adjust_stock(con, a, delta=5, reason="اصلاح", user=OWNER, date="2026-10-05")
        assert ledger.shrinkage(con, "2026-10-01", "2026-10-31") == 0
        ledger.add_move(con, a, 2, "adjust", offset=True)                   # NULL cost: stays out
        assert ledger.shrinkage(con, "2026-10-01", "2026-10-31") == 0
    with db.read() as con:
        bs = statements.balance_sheet(con, "2026-10-31")
        assert reports.monthly_series(con, "2026-10-01", "2026-10-31")[0]["expenses"] == 0
    eq = {r["label"]: r["amount"] for r in bs["liabilities_equity"]}
    assert bs["assets"][-1]["amount"] == eq["جمع بدهی‌ها و حقوق صاحبان سرمایه"]


def test_v3_stock_added_by_hand_is_not_profit(owner):
    with db.tx() as con:
        bank = con.execute("SELECT id FROM accounts WHERE kind = 'shop' ORDER BY id LIMIT 1").fetchone()[0]
        a, b = _product(con), _product(con)
        for p in (a, b):
            ledger.create_purchase(con, {"date": "2026-10-02", "account_id": bank,
                                         "items": [{"product_id": p, "qty": 10, "unit_cost": 100_000}]}, None, quiet=True)
        ledger.adjust_stock(con, a, delta=50, reason="موجودی اولیه", user=OWNER, date="2026-10-04")
        ledger.adjust_stock(con, b, delta=-2, reason="شکسته", user=OWNER, date="2026-10-04")
        # a's +50 must not cancel b's real loss, nor turn into a negative expense
        assert ledger.shrinkage(con, "2026-10-01", "2026-10-31") == 200_000
    with db.read() as con:
        assert reports.monthly_series(con, "2026-10-01", "2026-10-31")[0]["expenses"] == 200_000
