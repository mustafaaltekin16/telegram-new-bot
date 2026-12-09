-- Gazete düzeni: kategori yerine bölüm, etiketler, konu (topic) kimlikleri.

ALTER TABLE stories RENAME COLUMN category TO section;
UPDATE stories SET section = CASE section
  WHEN 'model_release' THEN 'ai_models'
  WHEN 'research' THEN 'ai_models'
  WHEN 'open_source' THEN 'ai_models'
  WHEN 'claude_ecosystem' THEN 'ai_dev'
  WHEN 'agents_devtools' THEN 'ai_dev'
  WHEN 'security_policy' THEN 'security'
  ELSE section END;

ALTER TABLE stories ADD COLUMN tags TEXT;                 -- JSON liste
ALTER TABLE stories ADD COLUMN tr_details TEXT;           -- JSON liste: açılır detay maddeleri
ALTER TABLE stories ADD COLUMN selected_at TEXT;          -- paylaşılmak üzere seçildiği an
ALTER TABLE stories ADD COLUMN posted_at TEXT;            -- bölüm gönderisinin kuyruğa alındığı an
ALTER TABLE stories ADD COLUMN headline_at TEXT;          -- Manşet duyurusu için işaretlendiği an
ALTER TABLE stories ADD COLUMN longread_url TEXT;
ALTER TABLE stories ADD COLUMN longread_attempts INTEGER NOT NULL DEFAULT 0;
CREATE INDEX ix_stories_posted ON stories(posted_at);

ALTER TABLE outbox ADD COLUMN thread_id INTEGER;          -- NULL = konusuz düz akış

-- Botun oluşturduğu konular. Anahtar bir bölüm kimliği ya da 'front' / 'chat'.
CREATE TABLE topics (
  chat_id TEXT NOT NULL,
  key TEXT NOT NULL,
  thread_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  closed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, key)
);
