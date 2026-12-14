-- Blog content automation state, approval queue, and n8n bridge settings (content.db)

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline_run_id TEXT NOT NULL UNIQUE,
    wp_post_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending_approval',
    title TEXT NOT NULL,
    seo_title TEXT NOT NULL DEFAULT '',
    meta_description TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL DEFAULT '',
    focus_keyword TEXT NOT NULL DEFAULT '',
    secondary_keywords TEXT NOT NULL DEFAULT '[]',
    search_intent TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    preview_url TEXT NOT NULL DEFAULT '',
    published_url TEXT NOT NULL DEFAULT '',
    products_json TEXT NOT NULL DEFAULT '[]',
    images_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '[]',
    qc_report_json TEXT NOT NULL DEFAULT '{}',
    qc_status TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    feedback TEXT NOT NULL DEFAULT '',
    revision_count INTEGER NOT NULL DEFAULT 0,
    decided_by INTEGER,
    decided_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_slug ON articles(slug);
