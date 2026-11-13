"""Valued stock moves: a document date on every move (BUG-07), a `revalue` move that keeps a cost set by hand
(BUG-01), and a cost on past write-offs so they reach the income statement (BUG-02).

Frozen copy of ledger._step (a migration must not change when the ledger does)."""


def _step(stock, avg, qty, unit_cost, kind):
    if kind == "revalue":
        return stock, unit_cost
    if qty > 0 and unit_cost is not None:
        avg = unit_cost if avg <= 0 else (max(stock, 0) * avg + qty * unit_cost) / (max(stock, 0) + qty)
    return stock + qty, avg


def up(con):
    from app.core import db as core_db

    if "date" not in {r[1] for r in con.execute("PRAGMA table_info(stock_moves)")}:
        con.execute("ALTER TABLE stock_moves ADD COLUMN date TEXT")
    con.execute("""UPDATE stock_moves SET date = COALESCE(
                     CASE ref_type WHEN 'sale' THEN (SELECT date FROM sales WHERE id = ref_id)
                                   WHEN 'purchase' THEN (SELECT date FROM purchases WHERE id = ref_id) END,
                     substr(created_at, 1, 10)) WHERE date IS NULL""")
    con.execute("CREATE INDEX IF NOT EXISTS ix_moves_product_date ON stock_moves(product_id, date, id)")

    import json

    from app.modules.erp import books
    labels = {json.loads(p.read_text(encoding="utf-8"))["label"] for p in books.BOOK_FILES}
    today, now = core_db.today(), core_db.now()
    for pid, stored, active in con.execute("SELECT id, avg_cost, active FROM products").fetchall():
        stock, avg = 0, 0.0
        last = con.execute("SELECT MAX(id) FROM stock_moves WHERE product_id = ? AND qty != 0", (pid,)).fetchone()[0]
        for mid, qty, unit_cost, kind, note in con.execute(
                "SELECT id, qty, unit_cost, kind, note FROM stock_moves WHERE product_id = ? ORDER BY id", (pid,)).fetchall():
            # a write-off takes the cost it had. Not a loss (left without cost): an adjustment that only took back what a
            # recorded document moved (a book's, or «را از قبل داشت»), and the last one that emptied a retired duplicate
            retired = mid == last and stock + qty == 0 and not active
            if (kind == "adjust" and qty < 0 and unit_cost is None and not retired
                    and "را از قبل داشت" not in (note or "") and note not in labels):
                con.execute("UPDATE stock_moves SET unit_cost = ? WHERE id = ?", (avg, mid))
            stock, avg = _step(stock, avg, qty, unit_cost, kind)
        if abs(avg - stored) > 0.5:                 # today's cost was set by hand or by a count: keep it
            con.execute("""INSERT INTO stock_moves (product_id, qty, kind, unit_cost, note, created_at, date)
                           VALUES (?, 0, 'revalue', ?, 'ثبت قیمت فعلی', ?, ?)""", (pid, stored, now, today))
