# Mimari

newsbot tek bir Python sürecidir. Haber kaynaklarını çeker, haberleri "hikâye"lerde birleştirir, Gemini ile
sınıflandırıp puanlar, seçtiklerini Türkçe yazar ve bir kuyruktan (outbox) Telegram'a gönderir. Web sunucusu,
mesaj kuyruğu sistemi ya da ayrı bir veritabanı sunucusu yoktur: durum tek bir SQLite dosyasındadır.

## Akış

```mermaid
flowchart LR
    subgraph Kaynaklar
        RSS[RSS / Atom]
        HN[Hacker News]
        HF[Hugging Face]
        SEC[CISA KEV<br/>GitHub Advisories]
        TG[Telegram kanalları<br/>haber sayfaları]
    end

    Kaynaklar --> C[collect<br/>adaptörler]
    C --> PF[prefilter<br/>LLM'siz ön eleme]
    PF --> I[ingest<br/>tekillik, hikâyeye bağlama]
    I --> DB[(SQLite)]
    DB --> T[triage<br/>Gemini, 20'lik gruplar]
    T --> S[scoring + routing<br/>kodla son puan, eşik]
    S --> W[writer<br/>Türkçe başlık, özet, detay]
    W --> O[outbox]
    O --> SND[sender<br/>hız sınırı, tek gönderim]
    SND --> GRP[Telegram grubu<br/>bölümler / konular]

    GRP -. tepkiler, linkler, komutlar .-> IN[inbox<br/>getUpdates]
    IN --> DB
```

`pipeline.py` bu adımları her 60 saniyede bir sırayla çalıştırır: dinle → üye linkleri → topla → rollup →
triage → yayınla → manşet → günün özeti → haftalık özet → gönder → takip bildirimleri → bakım. Her aşama
ne yapacağına veritabanı durumundan karar verir; süreç döngü ortasında yeniden başlarsa en kötü ihtimalle bir
LLM isteği tekrarlanır. `scheduler.py` döngüyü sürekli çalıştırır,
tek süreç kilidini tutar ve takılan döngüyü yakalar.

## Modüller

| Katman | Dosyalar | Görev |
|---|---|---|
| Toplama | `collect/` | Her kaynak türü için bir adaptör (`feed`, `hn_algolia`, `hf_papers`, `cisa_kev`, `github_advisories`, `telegram_channel`, `page`); ortak tipler `collect/base.py` |
| Alım | `normalize.py`, `prefilter.py`, `ingest.py`, `stories.py`, `rollup.py` | URL ve başlık normalleştirme, LLM'siz eleme, tekillik, aynı olayı anlatan haberleri tek hikâyede toplama, gürültülü kaynakları günlük tek habere indirme |
| LLM | `llm/client.py`, `llm/triage.py`, `llm/writer.py`, `llm/longread.py`, `llm/prompts.py`, `llm/schemas.py` | Gemini sarmalayıcısı (hız sınırı, günlük bütçe, 429, yeniden deneme, JSON şema doğrulama), sınıflandırma, Türkçe yazım, uzun okuma |
| Karar | `scoring.py`, `routing.py`, `publish.py` | Son puan ve manşet kapısı (saf fonksiyonlar), hikâye durum makinesi, gönderilerin kuyruğa alınması |
| Telegram | `telegram/format.py`, `telegram/sender.py`, `telegram/inbox.py`, `telegram/forum.py`, `telegram/keyboard.py`, `telegram/topics.py` | HTML mesaj üretimi, outbox'ın gönderimi, gelen güncellemeler, konulu grup kurulumu, düğmeler |
| Okur özellikleri | `digest.py`, `weekly.py`, `members.py`, `shares.py`, `follows.py`, `feedback.py`, `brand.py`, `branding.py`, `intro.py` | Günün ve haftanın özeti, üye komutları, link yorumlama, konu takibi, tepkiler, kapak görselleri |
| Yönetim | `admin_commands.py`, `roles.py`, `managed_sources.py`, `overrides.py` | Telegram'dan yönetim paneli, grup üyeliğinden türeyen roller, çalışırken kaynak ve ayar değişikliği |
| Altyapı | `config.py`, `db.py`, `clock.py`, `observability.py`, `cli.py`, `evaluation.py` | Ayarlar, SQLite ve göçler, saat soyutlaması, yapılandırılmış log, komut satırı, altın set değerlendirmesi |

## Veri modeli

Göçler `src/newsbot/migrations/` altındadır ve açılışta sırayla uygulanır. Başlıca tablolar:

| Tablo | İçerik |
|---|---|
| `items` | Kaynaktan gelen her haber (ham kayıt) |
| `stories` | Aynı olayı anlatan haberlerin kümesi; paylaşım birimi haber değil hikâyedir |
| `source_state`, `source_settings` | Kaynağın çekim durumu, hata sayacı; Telegram'dan yapılan ayarlar |
| `outbox`, `outbox_stories` | Gönderilecek mesajlar ve hangi hikâyeye ait oldukları |
| `topics` | Gruptaki konuların (bölümlerin) kimlikleri, sohbete göre |
| `digests`, `weekly` | Gönderilmiş günlük ve haftalık özetler, anketler |
| `llm_usage` | Günlük LLM istek sayacı (bütçe) |
| `reactions`, `follows`, `shared_links` | Tepkiler, konu takipleri, üyelerin paylaştığı linkler |
| `setting_overrides`, `kv` | Telegram'dan değiştirilen ayarlar, küçük anahtar-değer durumları |

## Tasarım kararları

- **Sıfır maliyet.** Ücretsiz bir sanal makinede ve Gemini'nin ücretsiz katmanında çalışır. LLM'e gitmeden önce
  ucuz kurallarla eleme yapılır, sınıflandırma 20 haberlik gruplar halinde tek istekte yapılır ve yalnızca
  paylaşılacak haberler yazılır. Bot günde yaklaşık 40–60 istek kullanır; günlük bütçe güne eşit yayılır
  (`flow_burst`), son istekler her zaman yazara ayrılır.
- **Puanı model değil kod verir.** Model 1–10 arası bir önem puanı önerir; son puanı `scoring.py` kaynak sayısı,
  HN/HF ilgisi ve kaynak / olay tipi tavanlarıyla hesaplar. Manşet duyurusu için puan tek başına yetmez: uygun
  olay tipi ve resmi kaynak ya da en az iki bağımsız kaynak gerekir. Bu, modelin abartmasını sınırlar.
- **En fazla bir kez gönderim.** Her mesaj tekil bir anahtarla bir kez outbox'a girer ve gönderilmeden hemen
  önce `sending` olarak işaretlenir. Süreç gönderim sırasında çökerse satır açılışta `unknown` olur ve tekrar
  gönderilmez, yöneticiye bildirilir; çift paylaşım, kayıp mesajdan daha kötü kabul edildi.
- **Hikâye birimi.** Aynı haber birden fazla kaynaktan gelir. URL ve neredeyse aynı başlık eşleşmesi kodla,
  anlamsal eşleşme triage sırasında modelle yapılır; bağımsız kaynak sayısı puana katkı verir.
- **Saf çekirdek, ince kabuk.** Puanlama, biçimlendirme ve normalleştirme saf fonksiyonlardır; saat
  `clock.py` üzerinden enjekte edilir. Bu sayede 200'den fazla test ağ kullanmadan, birkaç günlük akışı elle
  ilerletilen saatle uçtan uca oynatabilir.
- **Webhook yok.** Bot Telegram'ı getUpdates ile dinler; gelen port açmak gerekmez, makine yalnızca dışarıya
  HTTPS bağlantısı kurar.
- **Sunucudan bağımsız.** Docker Compose ile çalışır, `newsbot once` ile cron'a da konabilir. Taşımak için
  `data/` klasörünü kopyalamak yeterlidir.
- **Değerlendirme.** `newsbot eval` etiketli bir altın set üzerinde sınıflandırmanın doğruluğunu ölçer; prompt
  ya da model değişikliği bununla denetlenir.
