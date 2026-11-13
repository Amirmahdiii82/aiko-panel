"""Valuation follow-ups: migration loss rule, past stock of uncosted units, product-detail discount."""
import shutil

from app.core import db as core_db
from app.modules.erp import db, ledger, statements

from .test_valuation import MIGRATIONS, _product


def test_the_migration_costs_a_count_shortage_but_not_a_retired_duplicate(data_dir, tmp_path):
    old = tmp_path / "old_migrations"
    old.mkdir()
    for f in MIGRATIONS.iterdir():
        if f.suffix in (".sql", ".py") and f.name < "0007":
            shutil.copy(f, old)
    database = core_db.Database("erp_old2", migrations=old, attach_core=False)
    database.migrate()
    now = "2026-10-20T10:00:00+03:30"
    with database.tx() as con:
        for pid, active, stock in ((1, 0, 0), (2, 1, 3)):
            con.execute("INSERT INTO products (id, sku, name, stock, avg_cost, active, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?)", (pid, f"S{pid}", f"p{pid}", stock, 100_000.0, active, now, now))
            con.execute("INSERT INTO stock_moves (product_id, qty, kind, unit_cost, created_at) VALUES (?,5,'opening',100000,?)",
                        (pid, now))
        # 1: a retired duplicate emptied by the tidy-up (same note as the count's); 2: short in the count, still active
        con.execute("INSERT INTO stock_moves (product_id, qty, kind, note, created_at) VALUES (1,-5,'adjust','شمارش ۱ آبان',?)", (now,))
        con.execute("INSERT INTO stock_moves (product_id, qty, kind, note, created_at) VALUES (2,-2,'adjust','شمارش ۱ آبان',?)", (now,))
    shutil.copy(MIGRATIONS / "0007_valued_moves.py", old)
    database.migrate()
    with database.read() as con:
        cost = {r[0]: r[1] for r in con.execute("SELECT product_id, unit_cost FROM stock_moves WHERE kind = 'adjust'")}
    assert cost == {1: None, 2: 100_000}


def test_a_past_balance_sheet_values_uncosted_units_at_the_current_cost(owner):
    with db.tx() as con:
        a = _product(con, stock=4)                                                  # site opening, cost unknown
        con.execute("UPDATE stock_moves SET date = '2026-10-01'")
        ledger.set_cost(con, a, 50_000, "x")                                         # typed today
    with db.read() as con:
        assert statements._stock_value(con, "2026-10-15") == (4, 200_000)


def test_product_detail_stats_follow_the_sale_discount(owner):
    with db.tx() as con:
        a = _product(con, stock=5, avg_cost=100_000)
        ledger.create_sale(con, {"discount": 50_000, "items": [{"product_id": a, "qty": 2, "unit_price": 300_000}]},
                           None, quiet=True)
    stats = owner.get(f"/api/erp/products/{a}").json()["stats"]
    assert (stats["revenue"], stats["profit"]) == (550_000, 350_000)
