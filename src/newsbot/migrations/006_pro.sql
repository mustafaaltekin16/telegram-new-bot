-- Görsel kapaklar, Telegram içi uzun okuma, anket, konu takibi ve haftalık özet.

-- Mesajla gönderilecek görsel dosyası (metin, görselin başlığı olur), zengin mesaj içeriği
-- (kabul edilmezse text_html gönderilir) ve anket (JSON: question, options, multiple).
ALTER TABLE outbox ADD COLUMN photo_path TEXT;
ALTER TABLE outbox ADD COLUMN rich_html TEXT;
ALTER TABLE outbox ADD COLUMN poll_json TEXT;

-- Uzun okumanın içeriği (JSON: lead, sections, source_url, source_name); Telegram içinde gösterilir.
ALTER TABLE stories ADD COLUMN longread_json TEXT;
-- Hikâye, üyelerin takip ettiği konularla karşılaştırıldı mı.
ALTER TABLE stories ADD COLUMN follow_checked INTEGER NOT NULL DEFAULT 0;
UPDATE stories SET follow_checked = 1;

-- Konunun simgesi (Telegram'ın konu simgeleri); ayarlıysa konu adı emojisiz yazılır.
ALTER TABLE topics ADD COLUMN icon_emoji_id TEXT;

-- Üyelerin takip ettiği konular: eşleşen haber paylaşılınca üyeye özelden haber verilir.
CREATE TABLE follows (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL,
  term TEXT NOT NULL,                      -- üyenin yazdığı hali
  term_fold TEXT NOT NULL,                 -- arama için sadeleştirilmiş hali
  created_at TEXT NOT NULL,
  UNIQUE (user_id, term_fold)
);

-- Haftanın Özeti ve "haftanın haberi" anketi.
CREATE TABLE weekly (
  week TEXT PRIMARY KEY,                   -- ISO hafta: '2026-W50'
  status TEXT NOT NULL,                    -- sent | skipped_empty
  story_ids TEXT,                          -- JSON: anketteki sırayla hikâyeler
  poll_results TEXT,                       -- JSON: anket kapatılınca seçenek başına oy
  prepared_at TEXT NOT NULL
);
