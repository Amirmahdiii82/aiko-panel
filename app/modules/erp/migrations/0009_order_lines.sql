-- The site's own lines of an order (JSON: product id, color id, qty, line total, discount) on its sale, so a plain
-- status change is told apart from an edited order without re-mapping products.
ALTER TABLE sales ADD COLUMN woo_lines TEXT;
