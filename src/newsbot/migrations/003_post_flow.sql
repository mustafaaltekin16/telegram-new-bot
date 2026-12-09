-- Yeni akış: her seçilen hikâye kendi bölümüne tek bir gönderi olarak gider.
-- Durumlar: candidate -> post_pending -> posted | archived.

-- Eski düzende paylaşılanlar: yeniden duyurulmasınlar, yeni özetlere de girmesinler (posted_at boş kalır).
UPDATE stories SET no_instant = 1, status = 'posted' WHERE status IN ('posted_instant', 'posted_digest');

-- Paylaşılmayı bekleyen taze hikâyeler yeni kuyruğa taşınır.
UPDATE stories SET
  selected_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
  headline_at = CASE WHEN status = 'instant_pending' THEN strftime('%Y-%m-%dT%H:%M:%SZ', 'now') END,
  status = 'post_pending'
WHERE status IN ('queued_digest', 'instant_pending')
  AND first_seen_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-48 hours');

UPDATE stories SET status = 'archived' WHERE status IN ('queued_digest', 'instant_pending', 'not_selected');
