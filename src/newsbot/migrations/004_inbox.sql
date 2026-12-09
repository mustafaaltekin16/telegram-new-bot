-- Botun dinlemesi: üyelerin paylaştığı linkler, yanıt mesajları ve Telegram'dan yönetilen kaynaklar.

-- Yanıt olarak gönderilecek mesajın hedefi (üyenin mesajı).
ALTER TABLE outbox ADD COLUMN reply_to INTEGER;

-- Üyelerin "Üyelerden" konusunda paylaştığı linkler ve botun yorumu.
CREATE TABLE shared_links (
  id INTEGER PRIMARY KEY,
  chat_id TEXT NOT NULL,
  thread_id INTEGER,
  message_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  user_name TEXT,
  url TEXT NOT NULL,
  note TEXT,                               -- üyenin linkle birlikte yazdığı metin
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | commented | known | unreadable | limit | failed | expired
  attempts INTEGER NOT NULL DEFAULT 0,
  title TEXT,
  tr_summary TEXT,
  tr_comment TEXT,
  caveat TEXT,
  story_id INTEGER,                        -- link gazetede zaten paylaşılmış bir habere aitse
  created_at TEXT NOT NULL,
  processed_at TEXT,
  digest_date TEXT,
  UNIQUE (chat_id, message_id)
);
CREATE INDEX ix_shared_links_status ON shared_links(status, id);

-- Kaynak ayarları: yapılandırma dosyasındaki kaynağın açık/kapalı durumu ya da Telegram'dan
-- eklenen kaynağın tanımı (config_json).
CREATE TABLE source_settings (
  source_id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 1,
  config_json TEXT,
  updated_by INTEGER,
  updated_at TEXT NOT NULL
);
