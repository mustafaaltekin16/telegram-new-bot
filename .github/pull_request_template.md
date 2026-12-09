## Ne değişti

<!-- Kısaca: ne yaptınız, neden. İlgili issue varsa: Closes #123 -->

## Nasıl denendi

<!-- Örn. pytest, `newsbot run --dry-run` ile ayrı DATA_DIR'de, test grubunda ekran görüntüsü -->

## Kontrol listesi

- [ ] `pytest` ve `ruff check src tests` yerelde geçiyor
- [ ] Davranış değiştiyse yeni ya da güncellenmiş test var
- [ ] Prompt, model ya da bölüm tanımı değiştiyse `newsbot eval` sonucu aşağıda
- [ ] Yeni ayar ya da komut eklendiyse README güncellendi
- [ ] Veritabanı değiştiyse yeni göç dosyası eklendi (`src/newsbot/migrations/00N_*.sql`), eskiler değiştirilmedi
- [ ] Repoya token, API anahtarı, gerçek grup id'si ya da kişisel veri girmedi
