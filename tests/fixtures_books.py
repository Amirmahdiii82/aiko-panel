"""A small, fully known set of books for characterisation tests, and a snapshot of every statement/report built on it.

`build_books()` fills an empty ERP database (use after the `owner` fixture). `snapshot()` returns plain dicts/numbers
so a later refactor can be compared against the numbers recorded in tests/test_characterize_erp.py.
All document dates are in the past (2026-09/10), so results do not depend on the day the tests run — except
`stock_value` of a *current* balance sheet, which uses today's stock (that is the point of the characterisation).
"""
from app.modules.erp import db, ledger, reports, statements

OWNER = {"id": None, "name": "امیر"}
PERIOD = ("2026-10-01", "2026-10-31")


def _ids():
    with db.read() as con:
        acc = {r["name"]: r["id"] for r in con.execute("SELECT id, name FROM accounts")}
        partners = [r[0] for r in con.execute("SELECT id FROM partners ORDER BY id")]
        cards = {r[0]: r[1] for r in con.execute("SELECT partner_id, id FROM accounts WHERE kind = 'partner'")}
    return acc, partners, cards


def build_books() -> dict:
    """Two partners put money in; two purchases (one with shipping); sales on four channels (paid, unpaid, with discount
    and shipping); expenses paid from the shop and from a partner's card; transfers; a write-off (adjust -1); and a
    purchase dated 2026-09-20 that is entered last (back-dated)."""
    acc, partners, cards = _ids()
    bank, cash = acc["حساب بانکی فروشگاه"], acc["صندوق نقدی"]
    ids = {"bank": bank, "cash": cash}
    with db.tx() as con:
        ledger.save_capital(con, {"date": "2026-10-01", "partner_id": partners[0], "kind": "in", "amount": 10_000_000,
                                  "account_id": bank}, OWNER)
        ledger.save_capital(con, {"date": "2026-10-01", "partner_id": partners[1], "kind": "in", "amount": 3_000_000,
                                  "account_id": bank}, OWNER)
        a = ids["rouge"] = ledger.create_product(con, {"name": "رژ لب", "price": 300_000}, None, quiet=True)
        b = ids["gloss"] = ledger.create_product(con, {"name": "لیپ گلاس", "price": 500_000}, None, quiet=True)
        c = ids["brush"] = ledger.create_product(con, {"name": "براش", "price": 60_000}, None, quiet=True)
        ledger.create_purchase(con, {"date": "2026-10-02", "account_id": bank, "shipping": 100_000, "items": [
            {"product_id": a, "qty": 10, "unit_cost": 200_000}, {"product_id": b, "qty": 5, "unit_cost": 300_000}]},
            None, quiet=True)
        ledger.create_purchase(con, {"date": "2026-10-02", "account_id": cash, "items": [
            {"product_id": c, "qty": 20, "unit_cost": 20_000}]}, None, quiet=True)
        ledger.create_sale(con, {"date": "2026-10-03", "channel": "in_person", "account_id": cash,
                                 "items": [{"product_id": a, "qty": 3, "unit_price": 300_000}]}, None, quiet=True)
        ledger.create_sale(con, {"date": "2026-10-04", "channel": "instagram", "paid": False,
                                 "items": [{"product_id": a, "qty": 1, "unit_price": 300_000}]}, None, quiet=True)
        ledger.create_sale(con, {"date": "2026-10-06", "channel": "website", "account_id": bank, "discount": 50_000,
                                 "shipping": 30_000, "items": [{"product_id": b, "qty": 2, "unit_price": 500_000}]},
                           None, quiet=True)
        ledger.create_sale(con, {"date": "2026-10-07", "channel": "agent", "account_id": cash, "items": [
            {"product_id": c, "qty": 4, "unit_price": 60_000, "discount": 10_000},
            {"product_id": a, "qty": 1, "unit_price": 300_000}]}, None, quiet=True)
        ledger.save_expense(con, {"date": "2026-10-05", "category": "تبلیغات", "amount": 100_000,
                                  "account_id": cards[partners[1]], "quiet": True}, OWNER)
        ledger.save_expense(con, {"date": "2026-10-08", "category": "بسته‌بندی", "amount": 40_000,
                                  "account_id": cash, "quiet": True}, OWNER)
        ledger.save_transfer(con, {"date": "2026-10-09", "from_account": cash, "to_account": bank, "amount": 200_000}, None)
        ledger.save_transfer(con, {"date": "2026-10-10", "from_account": bank, "to_account": cards[partners[0]],
                                   "amount": 500_000, "kind": "settlement"}, None)
        ledger.save_capital(con, {"date": "2026-10-20", "partner_id": partners[1], "kind": "out", "amount": 300_000,
                                  "account_id": bank}, OWNER)
        ledger.adjust_stock(con, b, delta=-1, reason="شکسته", user={"id": None, "name": "امیر"},
                       date="2026-10-11")                                                          # a write-off
        ledger.create_purchase(con, {"date": "2026-09-20", "account_id": bank, "items": [
            {"product_id": a, "qty": 4, "unit_cost": 250_000}]}, None, quiet=True)                  # back-dated
    return ids


def _rows(block: dict | list) -> list[tuple]:
    rows = block if isinstance(block, list) else block["rows"]
    return [(r["label"], r["amount"]) for r in rows if r["amount"] is not None]


def snapshot() -> dict:
    s, e = PERIOD
    with db.read() as con:
        products = {r["name"]: (r["stock"], round(r["avg_cost"], 2)) for r in con.execute("SELECT * FROM products")}
        income = statements.income_statement(con, s, e)
        rep = reports.report(con, s, e, "x")
        rep["totals"]["margin"] = round(rep["totals"]["margin"], 6)
        for p in rep["top_products"] + rep["worst_products"]:
            p["margin"] = round(p["margin"], 6)
        return {
            "products": products,
            "income_october": _rows(income),
            "income_missing_cost": income["missing_cost"],
            "income_all_time": _rows(statements.income_statement(con, "2000-01-01", "2100-01-01")),
            "balance_now_assets": _rows(statements.balance_sheet(con, db.today())["assets"]),
            "balance_now_liab_equity": _rows(statements.balance_sheet(con, db.today())["liabilities_equity"]),
            "balance_2026_10_15_assets": _rows(statements.balance_sheet(con, "2026-10-15")["assets"]),
            "balance_2026_10_15_liab_equity": _rows(statements.balance_sheet(con, "2026-10-15")["liabilities_equity"]),
            "cash_flow_october": _rows(statements.cash_flow(con, s, e)),
            "cash_flow_to_today": _rows(statements.cash_flow(con, "2000-01-01", db.today())),
            "report_totals": rep["totals"], "report_previous": rep["previous"],
            "report_channels": [(c["channel"], c["orders"], c["revenue"], c["gross"]) for c in rep["channels"]],
            "report_sellers": [(x["name"], x["orders"], x["revenue"], x["commission"]) for x in rep["sellers"]],
            "report_expense_categories": [(x["category"], x["amount"], x["n"]) for x in rep["expense_categories"]],
            "report_stock_spend": rep["stock_spend"],
            "report_monthly": [(m["key"], m["revenue"], m["gross"], m["expenses"], m["net"]) for m in rep["monthly"]],
            "report_inventory": {k: v for k, v in rep["inventory"].items() if k != "slow"},
            "report_missing_cost": rep["missing_cost"],
            "product_sales": [(p["name"], p["qty"], p["revenue"], p["profit"], round(p["margin"], 6))
                              for p in reports.product_sales(con, "2026-09-01", e)],
            "product_sales_website_only": [(p["name"], p["qty"], p["revenue"], p["profit"])
                                           for p in reports.product_sales(con, "2026-09-01", e, "website")],
        }
