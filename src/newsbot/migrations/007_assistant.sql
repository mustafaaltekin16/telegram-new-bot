-- Kişisel asistan: zamanı gelince silinecek grup mesajları.

-- Grupta yazılan bot komutu ve botun ona verdiği kısa yönlendirme yanıtı bir süre sonra silinir.
CREATE TABLE cleanup (
  chat_id TEXT NOT NULL,
  message_id INTEGER NOT NULL,
  delete_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX ix_cleanup_due ON cleanup(delete_at);

-- Gönderildikten bu kadar dakika sonra silinecek mesaj (boşsa silinmez).
ALTER TABLE outbox ADD COLUMN cleanup_minutes INTEGER;
