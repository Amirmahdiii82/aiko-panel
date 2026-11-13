"""Characterisation of the ERP numbers: create_sale through the API and the statements/reports on a fixed set of books.

These pin what the code does TODAY. A line marked `# BUG-xx: pinned current (wrong) value` is a known defect from
docs/audit/BACKLOG.md: whoever fixes it flips that assert. The books come from tests/fixtures_books.py.
"""
import pytest

from app.modules.erp import db, ledger

from .conftest import H, make_user
from .fixtures_books import build_books, snapshot


def _product(c, name, price, stock, cost):
    r = c.post("/api/erp/products", json={"name": name, "price": price, "stock": stock, "avg_cost": cost}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _row(sql, *args):
    with db.read() as con:
        return db.one(con.execute(sql, args))


def _moves(sale_id):
    with db.read() as con:
        return [(r["product_id"], r["qty"], r["kind"]) for r in con.execute(
            "SELECT * FROM stock_moves WHERE ref_type = 'sale' AND ref_id = ? ORDER BY id", (sale_id,))]


def _sale(c, **body):
    r = c.post("/api/erp/sales", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["id"]


FIELDS = "subtotal, discount, shipping, total, cogs, commission, paid, status, channel, seller_id"


def test_sale_with_two_lines_a_line_discount_shipping_and_a_seller_commission(owner):
    a, b = _product(owner, "رژ", 300_000, 10, 100_000), _product(owner, "گلاس", 100_000, 5, 40_000)
    sara = make_user(owner, "sara", {"erp": "seller"}, profile={"erp": {"commission_pct": 10}})
    sid = _sale(owner, channel="in_person", seller_id=sara, shipping=15_000, items=[
        {"product_id": a, "qty": 2, "unit_price": 300_000, "discount": 50_000},
        {"product_id": b, "qty": 1, "unit_price": 100_000}])
    # subtotal 700_000; discount = sum of line discounts 50_000; total = 700_000 - 50_000 + 15_000
    assert _row(f"SELECT {FIELDS} FROM sales WHERE id = ?", sid) == {
        "subtotal": 700_000, "discount": 50_000, "shipping": 15_000, "total": 665_000, "cogs": 240_000,
        "commission": 65_000, "paid": 1, "status": "done", "channel": "in_person", "seller_id": sara}
    assert _moves(sid) == [(a, -2, "sale"), (b, -1, "sale")]
    assert _row("SELECT stock, avg_cost FROM products WHERE id = ?", a) == {"stock": 8, "avg_cost": 100_000.0}
    assert _row("SELECT stock, avg_cost FROM products WHERE id = ?", b) == {"stock": 4, "avg_cost": 40_000.0}
    com = _row("SELECT category, amount FROM expenses WHERE sale_id = ?", sid)
    assert (com["category"], com["amount"]) == ("پورسانت فروش", 65_000)     # (700_000 - 50_000) * 10%, booked as an expense
    assert _row("SELECT code FROM sales WHERE id = ?", sid)["code"] == f"S-{sid}"
    with db.read() as con:
        lines = [dict(r) for r in con.execute(
            "SELECT product_id, qty, unit_price, unit_cost, line_total, discount FROM sale_items WHERE sale_id = ? ORDER BY id", (sid,))]
    assert lines == [{"product_id": a, "qty": 2, "unit_price": 300_000, "unit_cost": 100_000.0, "line_total": 600_000, "discount": 50_000},
                     {"product_id": b, "qty": 1, "unit_price": 100_000, "unit_cost": 40_000.0, "line_total": 100_000, "discount": 0}]


def test_a_sale_level_discount_replaces_the_line_discounts(owner):
    a, b = _product(owner, "رژ", 300_000, 10, 100_000), _product(owner, "گلاس", 100_000, 5, 40_000)
    sid = _sale(owner, channel="instagram", discount=20_000, paid=False, items=[
        {"product_id": a, "qty": 1, "unit_price": 300_000, "discount": 50_000},
        {"product_id": b, "qty": 1, "unit_price": 100_000}])
    sale = _row(f"SELECT {FIELDS} FROM sales WHERE id = ?", sid)
    # the typed sale discount wins; the 50_000 on the line is ignored for the total (it stays on the line row)
    assert (sale["subtotal"], sale["discount"], sale["total"]) == (400_000, 20_000, 380_000)
    assert (sale["cogs"], sale["commission"], sale["paid"]) == (140_000, 0, 0)
    assert _row("SELECT discount FROM sale_items WHERE sale_id = ? ORDER BY id", sid)["discount"] == 50_000


def test_selling_more_than_the_stock_goes_negative_and_void_restores(owner):
    a = _product(owner, "رژ", 300_000, 1, 100_000)
    sid = _sale(owner, channel="in_person", items=[{"product_id": a, "qty": 3, "unit_price": 300_000}])
    assert _row("SELECT stock FROM products WHERE id = ?", a)["stock"] == -2
    assert owner.post(f"/api/erp/sales/{sid}/void", json={"reason": "x"}, headers=H).status_code == 200
    assert _row("SELECT stock FROM products WHERE id = ?", a)["stock"] == 1
    assert _row("SELECT status, cogs FROM sales WHERE id = ?", sid) == {"status": "void", "cogs": 300_000}


def test_voiding_a_purchase_resets_a_hand_set_cost_to_the_move_history(owner):
    a = _product(owner, "رژ", 300_000, 5, 0)                    # 5 in stock, cost unknown
    with db.tx() as con:
        ledger.update_product(con, a, {"avg_cost": 120_000})     # the owner types the cost
        pur = ledger.create_purchase(con, {"items": [{"product_id": a, "qty": 5, "unit_cost": 100_000}]}, None, quiet=True)
    assert _row("SELECT avg_cost FROM products WHERE id = ?", a)["avg_cost"] == 110_000.0
    with db.tx() as con:
        ledger.void_purchase(con, pur, {"id": None, "name": "x"})
    # BUG-01: pinned current (wrong) value (avg_cost should be back to the hand-set 120_000)
    assert _row("SELECT stock, avg_cost FROM products WHERE id = ?", a) == {"stock": 5, "avg_cost": 0.0}


# ---------------------------------------------------------------- statements and reports on a fixed book

@pytest.fixture
def snap(owner):
    build_books()
    return snapshot()


def test_the_books_fixture_leaves_these_products(snap):
    # rouge: 10 @ 205_714.29 landed, sold 3+1+1, then 4 @ 250_000 bought back-dated -> weighted at entry time
    assert snap["products"] == {"رژ لب": (9, 225396.83), "لیپ گلاس": (2, 308571.43), "براش": (16, 20000.0)}


def test_income_statement(snap):
    income = [("فروش کالا", 2740000), ("تخفیف‌ها", -60000), ("هزینه ارسال دریافتی از مشتری", 30000),
              ("درآمد خالص", 2710000), ("بهای تمام‌شده کالای فروش‌رفته", -1725714), ("سود ناخالص", 984286),
              ("تبلیغات", -100000), ("بسته‌بندی", -40000), ("جمع هزینه‌ها", -140000), ("سود (زیان) خالص", 844286)]
    # BUG-02: pinned current (wrong) value (the written-off gloss, 1 x 308_571, is in no expense line; profit should be 535_715)
    assert snap["income_october"] == income
    assert snap["income_all_time"] == income
    assert snap["income_missing_cost"] == {"lines": 0, "revenue": 0, "products": 0, "stock_products": 0}


def test_balance_sheet_today(snap):
    assert snap["balance_now_assets"] == [
        ("حساب درگاه سایت", 0), ("حساب بانکی فروشگاه", 8780000), ("صندوق نقدی", 790000),
        ("طلب از مشتری‌ها (نسیه)", 300000), ("موجودی کالا", 2965714), ("جمع دارایی‌ها", 12835714)]
    assert snap["balance_now_liab_equity"] == [
        ("بدهی ثبت‌شده‌ای نیست", 0), ("جمع بدهی‌ها", 0), ("آورده خالص امیر", 9500000), ("آورده خالص تینا", 2800000),
        ("سود (زیان) انباشته", 844286),
        # BUG-02: pinned current (wrong) value (the write-off hides in this balancing line instead of in profit)
        ("موجودی اولیه و اصلاحات انبار", -308572),
        ("جمع حقوق صاحبان سرمایه", 12835714), ("جمع بدهی‌ها و حقوق صاحبان سرمایه", 12835714)]


def test_balance_sheet_of_a_past_date_has_no_stock(snap):
    # BUG-07: pinned current (wrong) value (stock is dated by entry time = today, so nothing was in stock on 15 Oct;
    # should be the 2_000_000-ish stock bought on 2 Oct, and the balancing line should be near 0)
    assert snap["balance_2026_10_15_assets"] == [
        ("حساب درگاه سایت", 0), ("حساب بانکی فروشگاه", 9080000), ("صندوق نقدی", 790000),
        ("طلب از مشتری‌ها (نسیه)", 300000), ("موجودی کالا", 0), ("جمع دارایی‌ها", 10170000)]
    assert snap["balance_2026_10_15_liab_equity"] == [
        ("بدهی ثبت‌شده‌ای نیست", 0), ("جمع بدهی‌ها", 0), ("آورده خالص امیر", 9500000), ("آورده خالص تینا", 3100000),
        ("سود (زیان) انباشته", 844286),
        ("موجودی اولیه و اصلاحات انبار", -3274286),         # BUG-07: pinned current (wrong) value
        ("جمع حقوق صاحبان سرمایه", 10170000), ("جمع بدهی‌ها و حقوق صاحبان سرمایه", 10170000)]


def test_cash_flow(snap):
    assert snap["cash_flow_october"] == [
        ("نقد ابتدای دوره", -1000000), ("دریافت از فروش", 2410000), ("پرداخت برای خرید کالا", -4000000),
        ("پرداخت هزینه‌ها", -40000), ("خالص جریان عملیاتی", -1630000), ("آورده شرکا", 13000000),
        ("برداشت شرکا", -300000), ("انتقال با کارت شخصی شرکا", -500000), ("خالص جریان شرکا", 12200000),
        ("خالص تغییر نقد", 10570000), ("نقد پایان دوره", 9570000)]      # the back-dated purchase (1_000_000) is in the opening
    assert snap["cash_flow_to_today"] == [
        ("نقد ابتدای دوره", 0), ("دریافت از فروش", 2410000), ("پرداخت برای خرید کالا", -5000000),
        ("پرداخت هزینه‌ها", -40000), ("خالص جریان عملیاتی", -2630000), ("آورده شرکا", 13000000),
        ("برداشت شرکا", -300000), ("انتقال با کارت شخصی شرکا", -500000), ("خالص جریان شرکا", 12200000),
        ("خالص تغییر نقد", 9570000), ("نقد پایان دوره", 9570000)]


def test_report_totals_channels_sellers_and_inventory(snap):
    zero = dict.fromkeys(["orders", "items", "revenue", "cogs", "gross", "margin", "expenses", "net", "discount",
                          "shipping", "unpaid", "avg_order"], 0)
    assert snap["report_totals"] == {"orders": 4, "items": 11, "revenue": 2710000, "cogs": 1725714, "gross": 984286,
                                     "margin": 0.363205, "expenses": 140000, "net": 844286, "discount": 60000,
                                     "shipping": 30000, "unpaid": 300000, "avg_order": 677500}
    assert snap["report_previous"] == zero
    assert snap["report_channels"] == [("website", 1, 980000, 362857), ("in_person", 1, 900000, 282857),
                                       ("agent", 1, 530000, 244286), ("instagram", 1, 300000, 94286)]
    assert snap["report_sellers"] == [("ثبت نشده", 3, 1730000, 0), ("سایت", 1, 980000, 0)]
    assert snap["report_expense_categories"] == [("تبلیغات", 100000, 1), ("بسته‌بندی", 40000, 1)]
    assert snap["report_stock_spend"] == 4000000
    assert snap["report_monthly"] == [("1405-07", 2710000, 984286, 140000, 844286)]
    assert snap["report_inventory"] == {"cost_value": 2965714, "retail_value": 4660000, "potential_profit": 1694286,
                                        "units": 27, "out_count": 0, "low_count": 1, "products": 3}
    assert snap["report_missing_cost"] == {"lines": 0, "revenue": 0, "products": 0, "stock_products": 0}


def test_product_sales(snap):
    # BUG-09: pinned current (wrong) value (the website sale had a 50_000 sale-level discount: gloss revenue should be
    # 950_000 and profit 332_857; the per-product report only knows line discounts)
    assert snap["product_sales"] == [("رژ لب", 5, 1500000, 471429, 0.314286), ("لیپ گلاس", 2, 1000000, 382857, 0.382857),
                                     ("براش", 4, 230000, 150000, 0.652174)]
    assert snap["product_sales_website_only"] == [("لیپ گلاس", 2, 1000000, 382857)]
