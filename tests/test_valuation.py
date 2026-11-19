"""Stock valuation (BUG-01, 02, 07, 08, 09): one replay rule, valued moves, the 0007 migration, shrinkage and discounts."""
import shutil
from pathlib import Path

from app.core import db as core_db
from app.modules.erp import db, ledger, reports, statements

from .fixtures_books import build_books, snapshot

OWNER = {"id": None, "name": "امیر"}
MIGRATIONS = Path(ledger.__file__).parent / "migrations"


def _product(con, name="کالا", **kw):
    return ledger.create_product(con, {"name": name, "price": 300_000, **kw}, None, quiet=True)


def _avg(pid):
    with db.read() as con:
        return con.execute("SELECT avg_cost FROM products WHERE id = ?", (pid,)).fetchone()[0]


def _replayed(con, pid):
    return ledger.replay(con.execute("SELECT qty, unit_cost, kind FROM stock_moves WHERE product_id = ? ORDER BY id", (pid,)))


# ---------------------------------------------------------------- BUG-08

def test_units_of_unknown_cost_take_the_first_known_cost(owner):
    with db.tx() as con:
        a = _product(con, stock=10)                                       # 10 units, cost unknown
        ledger.create_sale(con, {"items": [{"product_id": a, "qty": 5, "unit_price": 300_000}]}, None, quiet=True)
        ledger.create_purchase(con, {"items": [{"product_id": a, "qty": 5, "unit_cost": 100_000}]}, None, quiet=True)
    assert _avg(a) == 100_000                                             # was 50_000
    with db.tx() as con:
        ledger.recompute_product(con, a)
    assert _avg(a) == 100_000


# ---------------------------------------------------------------- BUG-01

def test_a_hand_cost_survives_every_rebuild(owner):
    with db.tx() as con:
        a = _product(con, avg_cost=90_000)                                # a cost, no stock yet
        ledger.update_product(con, a, {"avg_cost": 120_000})
        ledger.update_product(con, a, {"avg_cost": 120_000})              # unchanged: no second move
        n = con.execute("SELECT COUNT(*) FROM stock_moves WHERE kind = 'revalue' AND product_id = ?", (a,)).fetchone()[0]
        ledger.recompute_product(con, a)
    assert n == 2 and _avg(a) == 120_000


# ---------------------------------------------------------------- BUG-02

def test_a_write_off_is_an_expense_and_the_balance_sheet_still_balances(owner):
    with db.tx() as con:
        bank = con.execute("SELECT id FROM accounts WHERE kind = 'shop' ORDER BY id LIMIT 1").fetchone()[0]
        partner = con.execute("SELECT id FROM partners ORDER BY id LIMIT 1").fetchone()[0]
        ledger.save_capital(con, {"date": "2026-10-01", "partner_id": partner, "kind": "in", "amount": 1_000_000,
                                  "account_id": bank}, OWNER)
        a = _product(con)
        ledger.create_purchase(con, {"date": "2026-10-02", "account_id": bank,
                                     "items": [{"product_id": a, "qty": 4, "unit_cost": 100_000}]}, None, quiet=True)
        ledger.create_sale(con, {"date": "2026-10-03", "account_id": bank,
                                 "items": [{"product_id": a, "qty": 1, "unit_price": 300_000}]}, None, quiet=True)
        ledger.adjust_stock(con, a, delta=-2, reason="خراب", user=OWNER, date="2026-10-04")
        ledger.adjust_stock(con, a, delta=1, reason="پیدا شد", user=OWNER, date="2026-10-05")
    with db.read() as con:
        income = {r["label"]: r["amount"] for r in statements.income_statement(con, "2026-10-01", "2026-10-31")["rows"]}
        bs = statements.balance_sheet(con, "2026-10-31")
    equity = {r["label"]: r["amount"] for r in bs["liabilities_equity"]}
    assets = {r["label"]: r["amount"] for r in bs["assets"]}
    assert income["کسری و ضایعات انبار"] == -100_000 and income["سود (زیان) خالص"] == 100_000   # 300k - 100k - (2 lost - 1 found) x 100k
    assert equity["سود (زیان) انباشته"] == income["سود (زیان) خالص"]                           # P&L profit == balance-sheet profit
    assert assets["جمع دارایی‌ها"] == equity["جمع بدهی‌ها و حقوق صاحبان سرمایه"] == 1_100_000
    assert "موجودی اولیه و اصلاحات انبار" not in equity       # the found unit is netted in the shrinkage line


def test_an_adjustment_that_only_takes_back_a_document_is_no_loss(owner):
    with db.tx() as con:
        a = _product(con, stock=3, avg_cost=10_000)
        ledger.add_move(con, a, -3, "adjust", offset=True)
        assert ledger.shrinkage(con) == 0


# ---------------------------------------------------------------- BUG-09

def _sales_discount_invariant(con):
    revenue = sum(p["revenue"] for p in reports.product_sales(con, "2000-01-01", "2100-01-01"))
    wanted = con.execute("SELECT SUM(subtotal - discount) FROM sales WHERE status = 'done'").fetchone()[0]
    return revenue, wanted


def test_product_revenue_adds_up_to_gross_sales_minus_discount(owner):
    build_books()
    with db.tx() as con:
        a = _product(con, "الف", stock=20, avg_cost=100)
        b = _product(con, "ب", stock=20, avg_cost=100)
        # sale-level discount only (what the form sends), three lines so rounding is exercised
        ledger.create_sale(con, {"discount": 100_000, "items": [{"product_id": a, "qty": 1, "unit_price": 333_333},
                                                                 {"product_id": b, "qty": 2, "unit_price": 150_001}]},
                           None, quiet=True)
        # line discounts only (a site order: the sale's discount is the lines' sum, so nothing extra)
        ledger.create_sale(con, {"items": [{"product_id": a, "qty": 1, "unit_price": 200_000, "discount": 20_000}]},
                           None, quiet=True)
        # both: the sale-level discount wins (see create_sale)
        ledger.create_sale(con, {"discount": 50_000, "items": [{"product_id": b, "qty": 1, "unit_price": 200_000,
                                                                "discount": 20_000}]}, None, quiet=True)
        revenue, wanted = _sales_discount_invariant(con)
    assert abs(revenue - wanted) <= 3                                      # whole-toman rounding per product only


# ---------------------------------------------------------------- BUG-07 / the migration

def test_the_valuation_migration_keeps_every_number(owner):
    """The fixture book, taken back to the old shape (no document date, no revalue, no cost on write-offs), with a
    hand-set cost and an old-rule average on top, then migrated: nothing a statement shows changes."""
    ids = build_books()
    with db.tx() as con:
        ledger.update_product(con, ids["brush"], {"avg_cost": 25_000})                      # a hand cost
        con.execute("UPDATE products SET avg_cost = 77777.5 WHERE id = ?", (ids["gloss"],))  # an old-rule average
    before = snapshot()
    with db.tx() as con:
        before_costs = {r["id"]: r["avg_cost"] for r in con.execute("SELECT id, avg_cost FROM products")}
        con.execute("DELETE FROM stock_moves WHERE kind = 'revalue'")
        con.execute("UPDATE stock_moves SET date = NULL")
        con.execute("UPDATE stock_moves SET created_at = '2026-10-11T12:00:00+03:30' WHERE kind = 'adjust'")  # entered that day
        con.execute("UPDATE stock_moves SET unit_cost = NULL WHERE kind = 'adjust' AND qty < 0")
        con.execute("DROP INDEX ix_moves_product_date")
        import importlib.util
        spec = importlib.util.spec_from_file_location("m7", MIGRATIONS / "0007_valued_moves.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    with db.tx() as con:
        mod.up(con)
    with db.read() as con:
        rows = con.execute("SELECT * FROM stock_moves").fetchall()
        assert all(r["date"] for r in rows)
        late = con.execute("""SELECT m.date FROM stock_moves m JOIN purchases p ON p.id = m.ref_id AND m.ref_type = 'purchase'
                              WHERE p.date = '2026-09-20'""").fetchone()[0]
        for pid, avg in before_costs.items():                              # a recompute reproduces today's cost
            assert abs(_replayed(con, pid)[1] - avg) < 0.01, pid
    assert late == "2026-09-20"                                            # the move got the document's date, not the entry time
    after = snapshot()
    assert after == before


def test_the_migration_on_a_database_with_the_current_schema(data_dir, tmp_path):
    old = tmp_path / "old_migrations"
    old.mkdir()
    for f in MIGRATIONS.iterdir():
        if f.suffix in (".sql", ".py") and f.name < "0007":
            shutil.copy(f, old)
    database = core_db.Database("erp_old", migrations=old, attach_core=False)
    database.migrate()
    now = "2026-10-20T10:00:00+03:30"
    with database.tx() as con:
        for pid, name, stock, avg in ((1, "hand", 10, 120_000.0), (2, "shrunk", 4, 100_000.0), (3, "site", 5, 50_000.0)):
            con.execute("INSERT INTO products (id, sku, name, stock, avg_cost, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                        (pid, f"S{pid}", name, stock, avg, now, now))

        def move(pid, qty, kind, cost=None, note=None):
            con.execute("INSERT INTO stock_moves (product_id, qty, kind, unit_cost, note, created_at) VALUES (?,?,?,?,?,?)",
                        (pid, qty, kind, cost, note, now))
        move(1, 5, "opening", 0.0)                                  # 1: 5 uncosted + 5 bought, cost then typed by hand
        move(1, 5, "purchase", 100_000)
        move(2, 5, "purchase", 100_000)                             # 2: a write-off, and a document taken back
        move(2, -1, "adjust", None, "شکسته")
        move(2, 3, "purchase", 100_000)
        move(2, -3, "adjust", None, "PO-1 — بعد از شمارش این کالاها را از قبل داشت")
        move(3, 10, "opening", None)                                # 3: 10 of unknown cost, 5 sold, 5 bought at 100_000;
        move(3, -5, "sale")                                         #    the old rule stored 50_000
        move(3, 5, "purchase", 100_000)
    shutil.copy(MIGRATIONS / "0007_valued_moves.py", old)
    assert database.migrate() == ["0007_valued_moves.py"]
    with database.read() as con:
        for pid in (1, 2, 3):
            stock, avg = ledger.replay(con.execute("SELECT qty, unit_cost, kind FROM stock_moves WHERE product_id = ? ORDER BY id", (pid,)))
            p = con.execute("SELECT stock, avg_cost FROM products WHERE id = ?", (pid,)).fetchone()
            assert abs(avg - p["avg_cost"]) < 0.01, pid             # a recompute reproduces the stored cost
        assert con.execute("SELECT COUNT(*) FROM stock_moves WHERE kind = 'revalue'").fetchone()[0] == 2    # products 1 and 3
        loss = con.execute("SELECT unit_cost FROM stock_moves WHERE note = 'شکسته'").fetchone()[0]
        taken_back = con.execute("SELECT unit_cost FROM stock_moves WHERE note LIKE '%از قبل داشت'").fetchone()[0]
        assert loss == 100_000 and taken_back is None
        assert all(r[0] for r in con.execute("SELECT date FROM stock_moves"))
    assert database.migrate() == []
