"""Follow-ups from the review: F4 commission only on a real seller change, F6 void without restock keeps avg cost,
F9 seller cannot post line_total/keep_name, F10 seller product detail."""
from app.modules.erp import db, ledger

from .conftest import H, as_user, make_user
from .test_valuation import _avg, _product


def test_f4_editing_the_note_keeps_the_commission(owner):
    with db.tx() as con:
        pid = _product(con, stock=20, avg_cost=100_000)
    a = make_user(owner, "sara", {"erp": "seller"}, profile={"erp": {"commission_pct": 10}})
    with db.tx() as con:
        sid = ledger.create_sale(con, {"seller_id": a, "items": [{"product_id": pid, "qty": 1, "unit_price": 1_000_000}]}, None, quiet=True)
        con.execute("UPDATE staff SET commission_pct = 30 WHERE user_id = ?", (a,))
        ledger.update_sale(con, sid, {"seller_id": a, "note": "x", "paid": True}, {"id": None, "name": "x"})
        c = con.execute("SELECT commission FROM sales WHERE id = ?", (sid,)).fetchone()[0]
        e = con.execute("SELECT amount FROM expenses WHERE sale_id = ?", (sid,)).fetchone()[0]
    print("F4 after", c, e)
    assert c == 100_000 and e == 100_000


def test_f6_void_without_restock_keeps_avg_cost(owner):
    with db.tx() as con:
        pid = _product(con, stock=10, avg_cost=100_000)
        sid = ledger.create_sale(
            con, {"items": [{"product_id": pid, "qty": 1, "unit_price": 300_000, "unit_cost": 80_000}]}, None, quiet=True)
    before = _avg(pid)
    with db.tx() as con:
        ledger.void_sale(con, sid, None, "x", restock=False)
        stock = con.execute("SELECT stock FROM products WHERE id = ?", (pid,)).fetchone()[0]
        ledger.recompute_product(con, pid)
        shrink = ledger.shrinkage(con)
    print("F6 avg", before, _avg(pid), "shrink", shrink)
    assert _avg(pid) == before and stock == 9 and shrink == 80_000


def test_f9_seller_cannot_post_line_total(owner):
    with db.tx() as con:
        pid = _product(con, stock=20, avg_cost=100_000)
    make_user(owner, "sara", {"erp": "seller"}, profile={"erp": {"commission_pct": 10}})
    as_user(owner, "sara")
    r = owner.post("/api/erp/sales", json={"channel": "in_person", "items": [
        {"product_id": pid, "qty": 3, "unit_price": 500_000, "line_total": 1, "keep_name": True, "name": "x"}]}, headers=H)
    assert r.status_code == 200, r.text
    with db.read() as con:
        s = con.execute("SELECT subtotal, commission FROM sales").fetchone()
        n = con.execute("SELECT name FROM sale_items").fetchone()[0]
    print("F9 after", tuple(s))
    assert tuple(s) == (1_500_000, 150_000) and n != "x"


def test_f10_seller_can_open_product(owner):
    with db.tx() as con:
        pid = _product(con, stock=5, avg_cost=100_000)
    make_user(owner, "sara", {"erp": "seller"})
    as_user(owner, "sara")
    r = owner.get(f"/api/erp/products/{pid}")
    assert r.status_code == 200 and "avg_cost" not in r.json()["product"]
