-- The site order's last-modified time (GMT) on its sale: an older webhook/pull payload never undoes a newer state.
ALTER TABLE sales ADD COLUMN woo_modified TEXT;
