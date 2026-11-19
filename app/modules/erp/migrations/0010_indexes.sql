-- Lookups that scanned: reversing/deleting a sale or purchase's stock moves, a sale's commission expense, a purchase's lines.
CREATE INDEX IF NOT EXISTS ix_moves_ref ON stock_moves(ref_type, ref_id);
CREATE INDEX IF NOT EXISTS ix_expenses_sale ON expenses(sale_id);
CREATE INDEX IF NOT EXISTS ix_purchase_items_purchase ON purchase_items(purchase_id);
CREATE INDEX IF NOT EXISTS ix_purchase_items_product ON purchase_items(product_id);
