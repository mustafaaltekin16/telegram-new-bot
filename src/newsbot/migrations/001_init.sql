-- Tüm zaman damgaları UTC, 'YYYY-MM-DDTHH:MM:SSZ' biçiminde.

CREATE TABLE source_state (
  source_id TEXT PRIMARY KEY,
  etag TEXT,
  last_modified TEXT,
  next_poll_at TEXT,
  last_ok_at TEXT,
  last_error TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  bootstrapped_at TEXT                     -- NULL ise bir sonraki başarılı çekim "bootstrap" sayılır
);

CREATE TABLE stories (
  id INTEGER PRIMARY KEY,
  primary_item_id INTEGER,
  title_en TEXT NOT NULL,
  title_norm TEXT NOT NULL,
  category TEXT,
  event_type TEXT,
  llm_score INTEGER,
  final_score INTEGER,
  score_breakdown TEXT,                    -- JSON
  source_groups INTEGER NOT NULL DEFAULT 1,
  no_instant INTEGER NOT NULL DEFAULT 0,
  -- candidate | queued_digest | instant_pending | posted_instant | posted_digest | not_selected | archived
  status TEXT NOT NULL,
  tr_title TEXT,
  tr_summary TEXT,
  tr_why TEXT,
  grounded INTEGER,
  written_at TEXT,
  write_attempts INTEGER NOT NULL DEFAULT 0,
  digest_date TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);
CREATE INDEX ix_stories_status ON stories(status, final_score DESC);
CREATE INDEX ix_stories_seen ON stories(first_seen_at);

CREATE TABLE items (
  id INTEGER PRIMARY KEY,
  source_id TEXT NOT NULL,
  external_id TEXT NOT NULL,
  url TEXT NOT NULL,
  url_hash TEXT NOT NULL,
  discussion_url TEXT,
  title TEXT NOT NULL,
  title_norm TEXT NOT NULL,
  snippet TEXT,
  body_text TEXT,
  published_at TEXT,
  fetched_at TEXT NOT NULL,
  metrics TEXT,                            -- JSON {points, comments, upvotes}
  -- bootstrap | expired | filtered | held_rollup | rolled_up | pending_triage
  -- | url_dup | attached | triaged | irrelevant | error
  status TEXT NOT NULL,
  no_instant INTEGER NOT NULL DEFAULT 0,
  dup_of INTEGER,                          -- url_dup için aynı URL'li ilk haberin id'si
  triage_attempts INTEGER NOT NULL DEFAULT 0,
  triage TEXT,                             -- doğrulanmış triage JSON'u
  triaged_at TEXT,
  story_id INTEGER REFERENCES stories(id)
);
CREATE UNIQUE INDEX ux_items_ext ON items(source_id, external_id);
CREATE INDEX ix_items_url ON items(url_hash);
CREATE INDEX ix_items_status ON items(status, fetched_at);
CREATE INDEX ix_items_story ON items(story_id);

CREATE TABLE outbox (
  id INTEGER PRIMARY KEY,
  dedup_key TEXT NOT NULL UNIQUE,          -- 'instant:<story_id>' | 'digest:<YYYY-MM-DD>:<parça>' | 'admin:<anahtar>:<tarih>'
  kind TEXT NOT NULL,                      -- instant | digest | admin
  chat_id TEXT NOT NULL,
  text_html TEXT NOT NULL,
  preview_url TEXT,
  silent INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL,                     -- pending | sending | sent | unknown | failed | dry
  attempts INTEGER NOT NULL DEFAULT 0,
  not_before TEXT,
  tg_message_id INTEGER,
  error TEXT,
  created_at TEXT NOT NULL,
  sent_at TEXT
);
CREATE INDEX ix_outbox_state ON outbox(state, id);

CREATE TABLE outbox_stories (
  outbox_id INTEGER NOT NULL,
  story_id INTEGER NOT NULL,
  PRIMARY KEY (outbox_id, story_id)
);

CREATE TABLE digests (
  digest_date TEXT PRIMARY KEY,            -- yerel (İstanbul) tarih
  status TEXT NOT NULL,                    -- sent | skipped_empty
  story_ids TEXT,                          -- JSON
  degraded INTEGER NOT NULL DEFAULT 0,
  prepared_at TEXT
);

CREATE TABLE llm_usage (
  pacific_date TEXT NOT NULL,
  model TEXT NOT NULL,
  purpose TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  http_429 INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (pacific_date, model, purpose)
);

CREATE TABLE kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
