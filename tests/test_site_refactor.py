"""Hand-count message (BUG-27) and migrations 0010 (ERP) / 0003 (pricing): indexes exist and the hot queries use them."""
import shutil
import sqlite3
from pathlib import Path

import pytest

from app.core import db as coredb

ROOT = Path(__file__).resolve().parents[1] / "app" / "modules"
ERP_IDX = {"ix_moves_ref", "ix_expenses_sale", "ix_purchase_items_purchase", "ix_purchase_items_product"}
PRICING_IDX = {"idx_my_prices_crawl", "idx_offer_prices_crawl"}


def _indexes(path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    finally:
        con.close()


def _plan(path, sql, args=()):
    con = sqlite3.connect(path)
    try:
        return " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, args))
    finally:
        con.close()


def _db(name, mig_dir):
    return coredb.Database(name, migrations=mig_dir, attach_core=False)


@pytest.mark.parametrize("mod,idx", [("erp", ERP_IDX), ("pricing", PRICING_IDX)])
def test_migrations_from_empty_and_on_top_of_previous(data_dir, tmp_path, mod, idx):
    src = ROOT / mod / "migrations"
    scratch_dir = lambda n: tmp_path / n  # noqa: E731
    last = max(int(p.name[:4]) for p in src.iterdir() if p.suffix in (".sql", ".py"))
    # from zero
    fresh = _db(f"{mod}_fresh", src)
    fresh.migrate()
    assert idx <= _indexes(fresh.path) and fresh.version() == last
    # previous version first (copy without the newest file), then the rest
    prev_dir = scratch_dir("prev")
    prev_dir.mkdir()
    for p in src.iterdir():
        if p.suffix in (".sql", ".py") and int(p.name[:4]) < last:
            shutil.copy(p, prev_dir)
    old = _db(f"{mod}_old", prev_dir)
    old.migrate()
    assert not idx & _indexes(old.path) and old.version() == last - 1
    upgraded = _db(f"{mod}_old", src)
    assert len(upgraded.migrate()) == 1 and idx <= _indexes(upgraded.path)
    assert upgraded.migrate() == []                              # idempotent


def test_hot_queries_use_the_new_indexes(data_dir):
    erp, pr = _db("erp_q", ROOT / "erp" / "migrations"), _db("pr_q", ROOT / "pricing" / "migrations")
    erp.migrate()
    pr.migrate()
    for sql, name in [("SELECT DISTINCT product_id FROM stock_moves WHERE ref_type = 'sale' AND ref_id = 1", "ix_moves_ref"),
                      ("DELETE FROM expenses WHERE sale_id = 1", "ix_expenses_sale"),
                      ("SELECT * FROM purchase_items WHERE purchase_id = 1", "ix_purchase_items_purchase"),
                      ("SELECT * FROM purchase_items WHERE product_id = 1", "ix_purchase_items_product"),
                      ("SELECT qty, unit_cost, kind FROM stock_moves WHERE product_id = 1 ORDER BY id", "ix_moves_product")]:
        assert name in _plan(erp.path, sql), sql
    for sql, name in [("SELECT * FROM my_prices WHERE crawl_id >= 3", "idx_my_prices_crawl"),
                      ("SELECT * FROM offer_prices WHERE crawl_id >= 3", "idx_offer_prices_crawl")]:
        assert name in _plan(pr.path, sql), sql


def test_app_init_creates_the_indexes(client, data_dir):
    assert ERP_IDX <= _indexes(data_dir / "erp.db") and PRICING_IDX <= _indexes(data_dir / "pricing.db")
