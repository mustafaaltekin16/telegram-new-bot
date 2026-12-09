-- Telegram'dan yönetim, görsel gönderiler ve geri bildirim.

-- Mesajın altındaki düğmeler (JSON: satırlar halinde {text, url | data | copy, style}) ve büyük önizleme.
ALTER TABLE outbox ADD COLUMN buttons_json TEXT;
ALTER TABLE outbox ADD COLUMN preview_large INTEGER NOT NULL DEFAULT 0;

-- Haberin kapak görseli (sayfanın og:image adresi); gönderinin üstünde büyük önizleme olarak gösterilir.
ALTER TABLE stories ADD COLUMN image_url TEXT;
ALTER TABLE stories ADD COLUMN image_checked INTEGER NOT NULL DEFAULT 0;

-- Paylaşımın geldiği yer: group (Üyelerden konusu) | private (bota özelden) | published (özelden gelip grupta paylaşılan)
ALTER TABLE shared_links ADD COLUMN origin TEXT NOT NULL DEFAULT 'group';

-- Telegram'dan değiştirilen ayarlar; yapılandırma dosyasındaki değerlerin üstüne uygulanır.
CREATE TABLE setting_overrides (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_by INTEGER,
  updated_at TEXT NOT NULL
);

-- Üyelerin gönderilere verdiği tepkiler (geri bildirim): value +1 beğeni, -1 beğenmeme.
CREATE TABLE reactions (
  chat_id TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  value INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, message_id, user_id)
);
