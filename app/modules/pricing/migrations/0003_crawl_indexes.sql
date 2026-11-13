-- The primary keys lead with product_id/offer_id; history reads filter by crawl_id alone.
CREATE INDEX IF NOT EXISTS idx_my_prices_crawl ON my_prices(crawl_id);
CREATE INDEX IF NOT EXISTS idx_offer_prices_crawl ON offer_prices(crawl_id);
