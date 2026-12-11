-- Web ürünü: kullanıcılar, hesaplar, kanallar (admin şablonları ve kullanıcı ajanları), eşleşmeler.
-- Telegram gazetesi bu tabloları kullanmaz; aynı şema iki veritabanında da durur.

CREATE TABLE users (
  id INTEGER PRIMARY KEY,
  google_sub TEXT UNIQUE,                  -- Google hesabının değişmez kimliği
  email TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  avatar_url TEXT,
  role TEXT NOT NULL DEFAULT 'user',       -- user | admin
  created_at TEXT NOT NULL,
  last_seen_at TEXT
);

-- Kanalların ve kotaların sahibi hesaptır; her kullanıcının kişisel bir hesabı vardır.
-- Ekip hesabı (birden çok üye) ileride aynı yapıyla gelir.
CREATE TABLE accounts (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'personal',   -- personal | team
  name TEXT NOT NULL,
  plan TEXT NOT NULL DEFAULT 'free',       -- free | pro | team
  created_at TEXT NOT NULL
);

CREATE TABLE account_members (
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'owner',      -- owner | member
  PRIMARY KEY (account_id, user_id)
);
CREATE INDEX ix_account_members_user ON account_members(user_id);

-- Oturumlar: tarayıcıdaki çerezin özeti (SHA-256) saklanır, kendisi saklanmaz.
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX ix_sessions_user ON sessions(user_id);

-- Kanal: bir kaynak kümesi ve düz cümleyle yazılmış bir kalıp. Sahibi yoksa admin şablonu,
-- varsa bir hesabın ajanıdır.
CREATE TABLE channels (
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  category TEXT,
  criteria_text TEXT NOT NULL,             -- kullanıcının yazdığı hali
  criteria_norm TEXT NOT NULL DEFAULT '',  -- modele giden sınırlı ve sadeleştirilmiş hali
  keywords_json TEXT NOT NULL DEFAULT '[]',-- ön kapı: bunlardan biri geçmeyen haber modele gitmez
  gate_mode TEXT NOT NULL DEFAULT 'keywords', -- keywords | none (her aday haber modele gider)
  visibility TEXT NOT NULL DEFAULT 'private', -- public | private
  status TEXT NOT NULL DEFAULT 'active',   -- active | paused
  eval_minutes INTEGER NOT NULL DEFAULT 30,-- aday haberler en fazla bu kadar biriktirilir
  sort_order INTEGER NOT NULL DEFAULT 100,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_matched_at TEXT
);
CREATE INDEX ix_channels_account ON channels(account_id);

CREATE TABLE channel_sources (
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL,
  PRIMARY KEY (channel_id, source_id)
);
CREATE INDEX ix_channel_sources_source ON channel_sources(source_id);

CREATE TABLE subscriptions (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, channel_id)
);
CREATE INDEX ix_subscriptions_channel ON subscriptions(channel_id);

-- Hikâye x kanal kararı. Olumsuz kararlar da tutulur: aynı çift bir daha sorulmaz.
-- İş kuyruğu "satırı olmayan aday çift"tir.
CREATE TABLE channel_stories (
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  story_id INTEGER NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
  matched INTEGER NOT NULL,                -- 1 eşleşti | 0 eşleşmedi
  matched_by TEXT NOT NULL,                -- llm | rule (model uzun süre kullanılamadı) | gate (kapıdan geçmedi) | error
  score INTEGER,                           -- 1-10, bu kanalın okuru için önem
  reason TEXT,
  decided_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, story_id)
);
CREATE INDEX ix_channel_stories_feed ON channel_stories(channel_id, matched, decided_at);
CREATE INDEX ix_channel_stories_story ON channel_stories(story_id);

-- API'nin worker'a bıraktığı işler (site keşfi, ajan önizlemesi). Yapay zekayı yalnızca worker çağırır.
CREATE TABLE jobs (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  account_id INTEGER,
  user_id INTEGER,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed
  result_json TEXT,
  error TEXT,                              -- kullanıcıya gösterilebilir Türkçe açıklama
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_jobs_queue ON jobs(status, id);

-- Hesap başına günlük kullanım (ajan önizlemesi, keşif ...). Ücretli paket yalnızca sınırları değiştirir.
CREATE TABLE account_usage (
  account_id INTEGER NOT NULL,
  day TEXT NOT NULL,
  metric TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, day, metric)
);

-- Yöneticinin görmesi gereken durumlar (Telegram yerine yönetim panelinde gösterilir).
CREATE TABLE alerts (
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX ix_alerts_open ON alerts(resolved_at, id);

-- Kaynakların sahipliği ve tekilliği: aynı siteyi kaç kullanıcı eklerse eklesin kaynak tektir.
ALTER TABLE source_settings ADD COLUMN url_key TEXT;
ALTER TABLE source_settings ADD COLUMN origin TEXT NOT NULL DEFAULT 'admin';   -- admin | user
ALTER TABLE source_settings ADD COLUMN created_by_user INTEGER;
CREATE UNIQUE INDEX ux_source_settings_url_key ON source_settings(url_key) WHERE url_key IS NOT NULL;
