-- Comparative anchor discounts pushed to WooCommerce: tracks every product/variation
-- whose regular_price was raised to a realistic competitor high while keeping our real
-- selling price as sale_price, so updates and one-click reverts never lose the real price.
CREATE TABLE IF NOT EXISTS discount_state (
    product_id          INTEGER NOT NULL,
    variation_id        INTEGER NOT NULL DEFAULT 0,   -- 0 for simple products, >0 for variations
    original_regular    INTEGER NOT NULL,             -- regular_price before we touched it (Toman)
    applied_regular     INTEGER NOT NULL,             -- crossed-out competitor regular_price we set
    applied_sale        INTEGER NOT NULL,             -- our selling price kept as sale_price
    discount_pct        REAL NOT NULL,
    source_site         TEXT,
    source_price        INTEGER,
    source_url          TEXT,
    applied_at          TEXT NOT NULL,
    PRIMARY KEY (product_id, variation_id)
);

CREATE INDEX IF NOT EXISTS idx_discount_state_product ON discount_state(product_id);
