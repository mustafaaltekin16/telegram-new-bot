# newsbot — Teknoloji Gazetesi botu

[![CI](https://github.com/mustafaaltekin16/telegram-new-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/mustafaaltekin16/telegram-new-bot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3-26A5E4?logo=telegram&logoColor=white)
![Gemini](https://img.shields.io/badge/LLM-Gemini-8E75B2?logo=googlegemini&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-2496ED?logo=docker&logoColor=white)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

Yazılım ekipleri için sade bir Telegram haber grubu. Bot; yapay zeka, yazılım geliştirme, cloud/DevOps ve
güvenlik haberlerini ~50 kaynaktan toplar, Gemini ile sınıflandırıp puanlar ve seçtiklerini Türkçe, kısa
gönderiler olarak iki haber konusundan ilgili olanına paylaşır.

## Teknik özet

| | |
|---|---|
| **Ne yapar** | ~50 kaynaktan (RSS, Hacker News, Hugging Face, CISA KEV, GitHub Advisories, Telegram kanalları) haber toplar, tekilleştirir, LLM ile sınıflandırıp puanlar, Türkçe özet yazar ve konulu bir Telegram grubunda paylaşır |
| **Teknolojiler** | Python 3.12 · asyncio · aiogram 3 · httpx · Google Gemini (`google-genai`) · Pydantic · SQLite · trafilatura · Pillow · structlog · Docker Compose · GitHub Actions |
| **Mimari** | Tek süreç, 60 sn'lik yeniden girilebilir döngü; durum tek SQLite dosyasında, sürümlü göçlerle. Outbox deseniyle "en fazla bir kez" gönderim. Ayrıntı: [docs/MIMARI.md](docs/MIMARI.md) |
| **LLM kullanımı** | Toplu sınıflandırma (20 haber / istek), JSON şema doğrulama, günlük istek bütçesi ve hız sınırı; son puanı model değil kod verir. Etiketli altın set ile değerlendirme (`newsbot eval`) |
| **Maliyet** | Aylık sıfır: ücretsiz bir sanal makine ve Gemini ücretsiz katmanı, günde ~40–60 LLM isteği |
| **Test** | 200'den fazla test; sahte kaynak, LLM ve Telegram ile birkaç günlük akış ağsız, uçtan uca oynatılır. Her push ve PR'da CI: ruff, pytest, Docker derlemesi |
| **Yönetim** | Web paneli yok: yönetim bota özelden yazılan komutlar ve düğmeli panelle yapılır; roller Telegram grup üyeliğinden türetilir |

- **Her haber kendi konusuna** tek tek ve sessizce düşer: kalın başlık, 1–2 cümlelik özet, dokununca açılan
  "Detay" kutusu, kaynak linki ve etiketler (`#python`, `#kubernetes`, `#claude`…).
- **Çok önemli haber** (büyük sürüm, kırıcı değişiklik, güvenlik olayı) bildirimli gider ve başında
  **🔴 ÖNEMLİ** yazar.
- **Günün Özeti** her sabah 09:00'da her haber konusuna gelir: o konuda son 24 saatin en iyi haberleri, her
  biri gönderisine linkli tek satır.
- **Günün Özeti kapaklı gelir**: bot her sabah günün manşetlerinden bir gazete kapağı görseli üretir.
- **Uzun okuma**: en önemli haberler için 300–450 kelimelik Türkçe açıklama yazısı; gönderinin içinde, detayın
  altında ikinci bir açılır kutu olarak durur.
- **Haftanın özeti** cuma 17:00'de gelir: haftanın en çok ilgi gören haberleri ve "haftanın haberi" anketi.
- **Herkesin kişisel asistanı**: bot, özel sohbette her üyenin kendi asistanıdır. Link gönderilince özetler ve
  kartı Linkler'e koyar; bir kelime yazılınca arşivde arar; haberin altındaki **takip et** düğmesiyle konu
  takibi açılır ve o konuda haber çıkınca özelden bildirim gelir. Orada yazılanı yalnızca o kişi görür.
- Aynı haber birden fazla kaynaktan gelse de bir kez paylaşılır.

## Gazetenin yapısı

Gazete bir kanal değil, **konuları (topics) açık özel bir gruptur**; Telegram'da bölümler yalnızca gruplarda var.

| Konu | İçerik | Üye yazabilir mi |
|---|---|---|
| 🧠 Yapay Zeka | Yeni modeller ve araştırmalar; AI ile geliştirme: Claude Code, skills, MCP, agent araçları, Copilot/Cursor/Codex, model API'leri | Hayır |
| 💻 Yazılım ve Altyapı | Dil ve framework sürümleri, geliştirici araçları; Kubernetes, Docker, bulut, CI/CD, veritabanları; güvenlik açıkları; sektör gündemi | Hayır |
| 🔗 Linkler | Üyelerin asistana gönderdiği linklerin kartları: kimin paylaştığı, özet ve yorum | Hayır (kartları bot koyar) |
| 💬 Sohbet | Üyelerin tartışması; sabitlenmiş tanıtım, duyurular, Haftanın Özeti ve anketi | Evet |
| Genel | Telegram'ın silinemeyen varsayılan konusu: kapalı ve gizli | Hayır |

**Bölüm ve konu ayrı şeylerdir.** Sınıflandırma altı bölümle yapılır (Modeller ve Araştırma, AI ile Geliştirme,
Yazılım Geliştirme, Cloud ve DevOps, Güvenlik, Sektör): eşikler, günlük sınırlar, `/rapor` ve özet başlıkları
bölüm bazındadır. Gruptaki konu sayısını sade tutmak için bölümler iki haber konusunda toplanır
(`config/sections.yaml`: `news_topics` ve her bölümün `topic` alanı). `news_topics` silinirse her bölüm kendi
konusu olur; `front_topic_name` verilirse ayrı bir Manşet konusu açılır ve özet ile duyurular oraya gider.
Düzen değişince `newsbot setup-forum --prune` eski konuları siler, eksikleri açar; ardından `newsbot brand`.

Okur ilgilenmediği konuyu sessize alır.

**Grup sade kalır.** Katılım, ayrılma, sabitleme ve konu düzenleme bildirimlerini bot anında siler
(`clean_service_messages`; botun "mesaj silme" yetkisi gerekir). Sohbet'te bir bot komutu yazılırsa
(`/ara` gibi) bot "bunu kişisel asistanda yapalım" diye kısa bir yanıt ve **🤖 Asistanı aç** düğmesi verir;
yanıt ve komut 1 saat sonra silinir (`group_hint_cleanup_minutes`). Grupta komut menüsü boştur.

Konusu olmayan bir sohbette (ör. düz bir kanal) bot tek akışa yazar: ayrı duyuru olmaz, önemli haberin
gönderisi bildirimli gider.

## Nasıl çalışır

Tek bir süreç 60 saniyede bir şu döngüyü çalıştırır:

1. **Topla** — `config/sources.yaml` içindeki kaynakları çeker (RSS/Atom, Hacker News, Hugging Face makaleleri,
   CISA KEV kataloğu, GitHub güvenlik duyuruları).
2. **Ön ele** — eski, filtre dışı ve daha önce görülen haberleri LLM'e göndermeden ayıklar. Aynı URL ya da
   neredeyse aynı başlık var olan hikâyeye bağlanır.
3. **Sınıflandır (triage)** — bekleyen haberleri 20'lik gruplar halinde tek istekte sınıflandırır: ilgili mi,
   **bölüm**, **olay tipi**, en fazla iki **etiket**, 1–10 önem puanı, daha önceki bir haberle aynı olay mı.
4. **Puanla ve yönlendir** — son puanı kod hesaplar (model puanı + kaç bağımsız kaynağın yazdığı + HN/HF ilgisi;
   kaynak ve olay tipi tavanlarıyla). Bölümün eşiğini geçen ve günlük sınırına takılmayan haber paylaşılır.
   Önemli haber duyurusu için puan tek başına yetmez: uygun olay tipi ve resmi kaynak ya da en az iki bağımsız kaynak
   gerekir. Puan paylaşımdan sonra da güncellenir; sonradan doğrulanan haber yine duyurulur (bir kez).
5. **Yaz** — yalnızca paylaşılacak haberler için makale metninden Türkçe başlık, özet, detay maddeleri ve
   "neden önemli" cümlesi. Uygunsa uzun okuma yazısı.
6. **Gönder** — mesajlar bir kuyruktan (outbox) gider; her mesaj en fazla bir kez gönderilir. Grup sınırına
   uymak için mesajlar arası 3,2 sn beklenir; sıra: yönetici uyarısı → duyuru → özet → gönderi.
7. **Takipler** — paylaşılan haber bir üyenin takip ettiği konuya uyuyorsa o üyeye özelden bildirim gider.

Döngüler arasında bot Telegram'ı dinler (getUpdates): özel mesajlar, düğmeler, tepkiler, sohbet içi arama ve
gruba katılan / ayrılan üyeler.

Sürüm feed'leri ve güvenlik katalogları günde tek toplu habere indirgenir ve asla duyuru üretmez.

## Kurulum

### 1. Telegram

1. [@BotFather](https://t.me/BotFather) ile `/newbot` komutunu kullanıp bir bot oluşturun, token'ı `.env`
   dosyasına `TELEGRAM_BOT_TOKEN` olarak yazın.
2. Telegram'da yeni bir **grup** açın (önce bir test grubu), Grup ayarları → **Konular**'ı açın ve
   "yeni üyeler geçmişi görsün" ayarını açık bırakın. Konuları yalnızca grup sahibi açabilir.
3. `newsbot invite` çalıştırın; yazdığı linke dokunup grubu seçin. Bot gereken yetkilerle (konuları yönet,
   mesaj sil, mesaj sabitle, üyeleri kısıtla, grup bilgilerini değiştir) yönetici olarak eklenir.
4. `newsbot find-chat` ile grubun id'sini (`-100…`) bulun ve `.env` dosyasına `TELEGRAM_CHAT_ID` olarak yazın.
5. `newsbot setup-forum` konuları oluşturur, haber konularını üyelere kapatır ve botun kapalı konuya
   yazabildiğini dener. Yazamıyorsa konuları açık bırakır ve bunu bildirir (`--no-close` ile aynı sonuç).
6. `newsbot send-test --section ai_dev` ile bir bölüme deneme mesajı atın.
7. Uyarı almak için bota özelden `/start` yazın ve kullanıcı id'nizi `ADMIN_USER_IDS` olarak girin.

Test grubundan asıl gruba geçerken yalnızca `TELEGRAM_CHAT_ID` değişir ve `setup-forum` yeniden çalıştırılır;
konu kimlikleri sohbete göre saklandığı için karışmaz.

### 2. Gemini

[Google AI Studio](https://aistudio.google.com/)'da bir API anahtarı oluşturun. `gemini-3.5-flash-lite` için
projenize tanınan günlük istek limitine (RPD) bakın ve `LLM_DAILY_BUDGET` değerini bunun yaklaşık %40'ı yapın.
Bot günde yaklaşık 40–60 istek kullanır. Ücretsiz katmanda gönderilen içerik Google tarafından ürün
geliştirmede kullanılabilir; bota yalnızca halka açık haber metinleri gider.

### 3. Uzun okuma

Uzun okuma yalnızca puanı 8 ve üzeri, kaynağa dayalı, makale gövdesi en az 2000 karakter olan haberler için,
günde en fazla 5 kez yazılır; yazılamazsa gönderi düğmesiz gider ve bekletilmez.

**Varsayılan: gönderinin içinde** (`longread_native: true`, `longread_in_post: true`). Yazı veritabanında
durur ve gönderide **Detay** kutusunun altına ikinci bir açılır kutu olarak, "⚡ Uzun okuma" başlığıyla
konur; bota gitmeye gerek kalmaz. Gönderi Telegram'ın 4096 karakter sınırına sığmazsa sırayla uzun okumanın
son bölümleri, sonra kutunun tamamı, en son detay maddeleri kısaltılır. Hiçbir şey herkese açık bir sayfaya
çıkmaz. Kurulum gerektirmez.

`longread_in_post: false` yapılırsa gönderide **⚡ Uzun okuma** düğmesi olur; düğme asistanı açar ve yazı
oraya başlıklı, maddeli bir "zengin mesaj" olarak gelir (uygulama desteklemiyorsa düz biçimli metin olarak).
Eski gönderilerdeki uzun okuma düğmeleri bu şekilde çalışmaya devam eder.

`longread_inline: true` yapılırsa düğme yazıyı grubun içinde, yalnızca dokunan kişinin gördüğü geçici bir
mesajla açmayı dener; olmazsa yine özel sohbete yönlendirir. Deneyseldir, varsayılan kapalıdır.

**Seçenek: Telegraph sayfası** (`longread_native: false`). `newsbot telegraph-setup` bir Telegraph hesabı açar
ve anahtarı `.env` dosyasına `TELEGRAPH_ACCESS_TOKEN` olarak ekler; `--test-page` bir deneme sayfası yayınlar.
Telegraph sayfaları **linki bilen herkese açıktır ve silinemez**. Bu yüzden sayfaya yalnızca haberin özeti ve
kaynak linki girer, yazar adı genel bir addır (`TELEGRAPH_AUTHOR_NAME`, varsayılan "Teknoloji Gazetesi") ve
kuru çalıştırmada (`--dry-run`) Telegraph'a hiç istek atılmaz.

### 4. Görsel kimlik

`newsbot brand` (ya da bota özelden `/marka`) gazetenin görsel kimliğini uygular:

- Botun ve grubun **profil fotoğrafı** (lacivert / krem zemin üzerinde serif "T" ve turuncu nokta). Grup
  fotoğrafı için botun "grup bilgisini değiştir" yetkisi gerekir; yoksa bot logoyu size dosya olarak gönderir,
  siz elle ayarlarsınız.
- **Konu simgeleri**: konu adındaki emoji yerine Telegram'ın konu simgesi kullanılır, adlar sadeleşir.
- **Sohbet içi arama** kipi açılır (`@bot kelime`).

Günün Özeti ve haftalık özet kapakları bot tarafından çizilir (Pillow; yazı tipleri DM Serif Display ve Barlow,
SIL OFL lisanslı, `src/newsbot/assets/fonts/` içinde). Kapak dosyaları `data/media/` altında durur ve 14 gün
sonra silinir. Kapak çizilemezse özet görselsiz gider.

### 5. Yerelde çalıştırma

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # Linux/macOS: .venv/bin/python
cp .env.example .env                                 # değerleri doldurun
.venv/Scripts/python -m newsbot collect --dry-run    # kaynaklar çekiliyor mu?
.venv/Scripts/python -m newsbot send-test            # bot gruba yazabiliyor mu?
.venv/Scripts/python -m newsbot run --dry-run        # mesajları göndermeden ekrana yazar
```

Bir kaynağın ilk çekiminde eski haberler "görüldü" olarak işaretlenir; yalnızca son 24 saatin birkaç haberi
işlenir ve hiçbiri duyuru olmaz.

## Akış: haber çıktığı anda

Haberler belirli saatlerde toplu atılmaz; kaynağında görüldüğü döngüde sınıflandırılır, yazılır ve bölümüne
düşer. Gecikmeyi kaynağın çekim aralığı belirler (resmi kaynaklar 15, diğerleri 30 dakikada bir; toplu sürüm ve
güvenlik katalogları günde bir).

Ücretsiz LLM kotasını gün ortasında bitirmemek için bir **akış payı** vardır (`flow_burst`): günlük bütçe güne
eşit yayılmış sayılır ve harcama bu çizginin en fazla 50 istek önüne geçebilir. Pay varken her haber beklemeden
işlenir; pay tükenirse bot haberleri biriktirerek (eski düzen) çalışır ve pay doldukça anlık akışa döner. Son
30 istek her zaman yazara ayrılır.

## Gönderinin görünümü

- En üstte küçük bir **olay satırı** (🚀 Büyük sürüm, ⚠️ Kırıcı değişiklik, 🛡 Güvenlik…), altında kalın başlık
  ve 1–2 cümlelik özet.
- Haber sayfasının kapak görseli (og:image) gönderinin **üstünde büyük** gösterilir (`post_images`). Görseli bot
  indirmez; Telegram gösterir. Görsel yoksa ya da alınamazsa gönderi görselsiz gider, bekletilmez.
- Linkler gönderinin altında **düğme** olur (`post_buttons`): 📖 Kaynağı aç · 💬 Tartışma. İkinci satırda
  haberin ilk etiketi için **🔔 #kubernetes takip et** düğmesi (`follow_buttons`): dokunan üyenin asistanı
  açılır, takip tek dokunuşla eklenir.
- Ayrıntılar dokununca açılan **Detay** kutusundadır; önemli haberlerde altında **⚡ Uzun okuma** kutusu da
  vardır. Etiketler (#python, #kubernetes…) tıklanabilir.
- Günün Özeti'nin altında **🤖 Kişisel asistan: ara, takip et, link özetle** düğmesi durur.
- Üyeler gönderiye 👍 / 👎 bırakır; bot bunları kaydeder (bkz. Geri bildirim).

## Üyeler için: kişisel asistan

Grup okuma ve sohbet yeridir; bot ise **herkesin kendi asistanıdır** ve özel sohbette çalışır. Orada
yazılanları, aranan ve takip edilen konuları yalnızca o kişi görür. Grubun üyesi olmayanlara bot hiç yanıt vermez.

**Asistana giden yollar.** Bot grubun her yerinden tek dokunuşla açılır ve açıldığı iş hazır gelir:

| Nerede | Düğme | Ne olur |
|---|---|---|
| Haber gönderisi | 🔔 #etiket takip et | Asistan açılır, etiket takibe alınır |
| Linkler kartı | ➕ Sen de link ekle | Asistan link bekler halde açılır |
| Günün Özeti | 🤖 Kişisel asistan | Karşılama ve alt klavye |
| Sabit tanıtım (Sohbet) | 🤖 Asistanı aç · 🔎 Haber ara | Asistan açılır / mesaj kutusuna `@bot ` yazılır |
| Yeni üye karşılaması | 🤖 Asistanı aç | Karşılama ve alt klavye |

Bota ilk kez gelen kişi, istediği işin sonucundan hemen sonra kısa bir karşılama da alır. Telegram'ın "Bu bot
ne yapabilir?" ekranı ve profil açıklaması `/tanitim` ile ayarlanır.

**Alt klavye.** Asistanda ekranın altında hep duran düğmeler: **📅 Bugün · 🔎 Ara · 🔔 Takiplerim · ❓ Yardım**
(yönetici ve kurucuda ayrıca **⚙️ Panel**). Komut ezberlemek gerekmez; komutlar yine de çalışır.

**Ne yazılırsa anlar:**

| Ne yazılır | Ne olur |
|---|---|
| Bir link | Okur, özetler, yorumlar; kartı **Linkler** konusuna kendisi koyar. Kişiye özeti gösterir, altında **📍 Linkler'de gör** ve **↩️ Geri al** (24 saat, `share_undo_hours`). Aynı link 30 gün içinde ikinci kez konmaz; var olan kart gösterilir. Link gazetede zaten paylaşılmış bir habere aitse o gönderi gösterilir. |
| Bir kelime (`kubernetes`) | Daha önce paylaşılan haberlerde arar (Türkçe harf duyarsız, son 180 gün); sonuçlar gönderilerine linkli. Altında **🔔 Takip et** düğmesi; sonuç yoksa "takip edeyim mi?" diye sorar. |
| `/bugun` · 📅 Bugün | Bugün paylaşılan haberler, bölümlere göre |
| `/ara kelime` · 🔎 Ara | Arama; düğme, yazdıkça sonuç gösteren sohbet içi aramayı da açar |
| `/takip kelime` | Konu takibi: başlığında, özetinde ya da etiketinde bu kelime geçen bir haber paylaşılınca bildirim |
| `/takipler` · 🔔 Takiplerim | Takip edilen konular (her birinin yanında bırakma düğmesi); `/birak kelime` da çalışır |
| `/start`, `/yardim` · ❓ Yardım | Asistanın kısa tanıtımı ve alt klavye |

`share_autopublish: false` yapılırsa eski akış döner: özet yalnızca kişiye gider, **📣 Grupta paylaş** düğmesi
kartı Linkler'e koyar. Linkler konusu üyelere kapalıdır; yöneticilerin oraya doğrudan attığı linkler yine
mesajın altında yanıtlanır.

**Takip bildirimi.** Takip edilen konuda haber çıkınca özelden kısa bir bildirim gelir: başlık, tek cümle,
**📰 Habere git** ve **🔕 Takibi bırak**. Üye başına en fazla 10 konu, günde en fazla 20 bildirim
(`follow_max_terms`, `follow_daily_cap`). Kısa kelimeler (≤3 harf, ör. `go`) yalnızca tam kelime olarak eşleşir.
Gruptan ayrılan üyenin takipleri silinir.

**Sohbet içi arama.** Herhangi bir sohbette mesaj kutusuna `@bot_adı kelime` yazınca arşivdeki haberler liste
olarak çıkar; listeyi yalnızca arayan görür, seçilen haber o sohbete başlığı, özeti ve linkiyle gönderilir.

**Karşılama.** Gruba yeni katılan üyeye Sohbet konusunda kısa bir hoş geldin mesajı ve **🤖 Asistanı aç**
düğmesi gider (`welcome_members`, saatte en fazla 6); katılım bildiriminin kendisi silinir.

- X / Twitter gönderileri herkese açık gömme servisi üzerinden okunur; giriş gerektiren içerik okunamaz.
- Sınırlar: üye başına günde 5, toplamda günde 25 yorum. Kota bittiyse paylaşım bekler; 6 saat içinde
  yorumlanamazsa yanıtsız kalır.
- Manşet düzeninde yorumlanan grup paylaşımları ertesi sabah Günün Özeti'nde ayrıca listelenir; sade düzende
  zaten kendi konularında durdukları için listelenmez.

**Tanıtım.** `/tanitim` (ya da `newsbot intro`) Sohbet'e (Manşet varsa oraya) kısa bir "konular, nasıl okunur,
kişisel asistanınız" mesajı gönderip sabitler; altında **🤖 Asistanı aç** ve **🔎 Haber ara** düğmeleri
vardır. Botun adını ("Teknoloji Gazetesi"), "Bu bot ne yapabilir?" metnini ve profil açıklamasını da ayarlar.
Yeniden çalıştırıldığında aynı mesajı günceller.

Bot mesajları Telegram'a kendisi sorarak alır (getUpdates); açık bir web sunucusu gerekmez. Aynı botu aynı
anda yalnızca **bir** süreç dinleyebilir: `newsbot run` sunucuda çalışırken başka bir yerde çalıştırmayın.

## Telegram'dan yönetim

Her şey bota **özelden** yazılarak yönetilir; grupta yazılan komutlar yanıt almaz.

**Roller Telegram'daki grup üyeliğinden çıkar** — ayrı bir kullanıcı listesi tutulmaz:

| Rol | Kim | Ne yapabilir |
|---|---|---|
| Kurucu | Grubun sahibi + `.env` içindeki `ADMIN_USER_IDS` | Her şey: ayarlar, yayını duraklatma, kaynak silme, tanıtım, yedek |
| Yönetici | Grubun yöneticileri | Kaynak ekleme / açma / kapatma, durum ve rapor |
| Üye | Grubun üyeleri | Link özeti, arama, konu takibi, uzun okuma, günün haberleri |
| — | Grupta olmayanlar | Hiçbir şey: bot yanıt vermez, arama sonucu döndürmez, uzun okumayı göstermez |

Birine yetki vermek için onu Telegram'da grubun yöneticisi yapmak yeterlidir; bot değişikliği 10 dakika içinde görür.

| Komut | Rol | Ne yapar |
|---|---|---|
| `/panel` | Yönetici | Düğmeli yönetim paneli: kaynaklar, durum, rapor, ayarlar, yayını duraklat |
| `/kaynaklar` | Yönetici | Takip edilen kaynaklar, bölümlere göre; açık / kapalı / çekilemiyor |
| `/kaynak <id>` | Yönetici | Kaynağın kartı: ayarları, sağlığı, son 7 günde çıkan haber ve tepkiler; Aç / Kapat / Sil düğmeleri |
| `/kaynak_ekle <adres> [bölüm]` | Yönetici | Yeni kaynak ekler (aşağıya bakın) |
| `/kaynak_kapat <id>`, `/kaynak_ac <id>` | Yönetici | Kaynağı durdurur / yeniden açar |
| `/durum` | Yönetici | Yayın, akış kipi, son döngü, kaynak sağlığı, kota, kuyruk |
| `/rapor` | Yönetici | Son 7 gün: bölümlere ve kaynaklara göre gönderi ve tepkiler, en çok beğenilenler, hiç haber çıkarmayan kaynaklar |
| `/ayarlar` | Kurucu | Düğmelerle ayar değiştirme: akış payı, görseller, düğmeler, duyuru eşiği ve sınırı, sessiz saatler, özet saati ve kapağı, haftalık özet (gün, saat, anket), uzun okuma, üye paylaşım ve takip sınırları, karşılama, bölüm eşikleri ve günlük sınırları |
| `/duraklat`, `/devam` | Kurucu | Yayını durdurur / sürdürür (haber toplama sürer; bekleyenler sonra paylaşılır) |
| `/kaynak_sil <id>` | Kurucu | Telegram'dan eklenmiş (➕) kaynağı siler |
| `/tanitim` | Kurucu | Tanıtım mesajını gönderir / günceller, sabitler |
| `/duyuru <metin>` | Kurucu | Sohbet'e (Manşet varsa oraya) bildirimli bir duyuru yazar; önce önizleme gösterir, **Yayınla** düğmesiyle gider |
| `/marka` | Kurucu | Görsel kimliği uygular: bot ve grup fotoğrafı, konu simgeleri, sohbet içi arama |
| `/yedek` | Kurucu | Veritabanının yedeğini dosya olarak özel sohbete gönderir |
| `/roller` | Kurucu | Kim neyi yapabilir |

**`/kaynak_ekle` neleri kabul eder**

| Adres | Nasıl izlenir |
|---|---|
| RSS / Atom feed'i ya da feed'i olan bir site | Feed |
| `github.com/sahip/depo` | Deponun sürümleri |
| `@kanal` ya da `t.me/kanal` | Herkese açık Telegram kanalının gönderileri (özel kanallar ve gruplar okunamaz) |
| Feed'i olmayan bir haber listesi sayfası | Sayfaya eklenen yeni haber linkleri (sezgisel; gürültülü çıkarsa kapatın) |

Bot eklemeden önce adresi dener ve son üç başlığı gösterir. Telegram'dan eklenen kaynak resmi sayılmaz: tek başına
önemli haber duyurusu üretmez, puanı en fazla 7, günde en fazla 5 haber. Daha ince ayar (anahtar kelime filtresi, toplu
sürüm kipi, puan tavanı) gerekiyorsa kaynak `config/sources.yaml` dosyasına taşınır.

Değişiklikler hemen geçerlidir ve veritabanında durur (`source_settings`, `setting_overrides`); dosyadaki değerlerin
üstüne uygulanır, sunucuyu yeniden başlatmak gerekmez. Her işlem kim tarafından yapıldığıyla loglanır
(`admin.command`, `admin.button`, `settings.changed`).

## Geri bildirim

Üyelerin gönderilere bıraktığı tepkiler kaydedilir (👎 ve benzerleri olumsuz, diğer tepkiler olumlu; anonim
tepkiler sayılmaz). Kullanıldığı yerler: `/rapor` (bölüm ve kaynak bazında), `/kaynak <id>` kartı ve Günün
Özeti'nde en az iki beğeni alan haberin yanındaki 👍 sayısı. Tepkiler haber seçimini otomatik değiştirmez; hangi
kaynağın ve eşiğin işe yaradığına bakıp `/ayarlar` ve `/kaynak_kapat` ile siz karar verirsiniz.

**Haftalık özet.** Cuma 17:00'de (`weekly_weekday`, `weekly_hour`) Sohbet'e (Manşet varsa oraya) haftanın en
çok beğenilen ve en yüksek puanlı 8 haberi kapak görseliyle gelir; ardından Sohbet'te "Haftanın haberi
hangisiydi?" anketi açılır.
Bir sonraki hafta anket kapatılır ve kazanan yeni özetin başında anılır. `/durum` en çok takip edilen konuları
da gösterir.

## Komutlar

| Komut | Ne yapar |
|---|---|
| `newsbot run` | Sürekli çalışır. |
| `newsbot once` | Tek döngü çalıştırır (cron ile kullanılabilir). |
| `newsbot collect [--dry-run]` | Tüm kaynakları şimdi çeker, sonucu tablo olarak yazar. |
| `newsbot triage` | Bekleyen haberleri şimdi sınıflandırır, puan dökümünü gösterir. |
| `newsbot report [--hours N]` | Son hikâyeleri bölüm, etiket, durum ve puan dökümüyle listeler. |
| `newsbot digest [--dry-run]` | Günün Özeti'ni şimdi hazırlar; `--dry-run` yalnızca gösterir. |
| `newsbot invite` | Botu gruba ya da kanala yönetici olarak ekleme linklerini yazar. |
| `newsbot find-chat` | Botun eklendiği kanal ve grupların id'lerini listeler. |
| `newsbot setup-forum [--no-close] [--prune] [--adopt ANAHTAR=KONU_ID] [--forget ANAHTAR]` | Gazetenin konularını kurar; `--prune` yapılandırmada artık olmayan konuları içindekilerle birlikte siler. |
| `newsbot send-test [--section KİMLİK]` | Bot yetkisini denetler, test mesajı atar. |
| `newsbot intro` | Tanıtım mesajını gönderir, sabitler; botun adını ve profilini ayarlar. |
| `newsbot brand` | Görsel kimliği uygular: bot ve grup fotoğrafı, konu simgeleri, sohbet içi arama. |
| `newsbot sample` | Görünümü denemek için yöneticiye örnek bir haber, özet kapağı ve uzun okuma gönderir. |
| `newsbot telegraph-setup [--test-page]` | Uzun okuma için Telegraph hesabı açar. |
| `newsbot status` | Kota kullanımı, kuyruklar, konular, kaynak sağlığı. |
| `newsbot loglevel DEBUG` | Çalışan sürecin log seviyesini yeniden başlatmadan değiştirir. |
| `newsbot eval` | Etiketli altın set üzerinde sınıflandırma doğruluğunu ölçer. |

`--dry-run` Telegram'a göndermez; `run` ve `once` ile kullanıldığında veritabanı yine güncellenir, bu yüzden
denemeler için ayrı bir `DATA_DIR` kullanın.

## Ayarlar

- **Bölümler, etiketler, okur kitlesi:** `config/sections.yaml` (bölüm eşiği `min_score`, günlük sınır `daily_cap`).
- **Kaynaklar:** `config/sources.yaml`. Yeni kaynak bir kayıt eklemektir; alanların anlamı dosyanın başında.
- **Eşikler ve saatler:** `config/scoring.yaml` (duyuru eşiği ve günlük sınırı, sessiz saatler, özet saati ve
  kapağı, haftalık özet, uzun okuma koşulları ve kipi, takip sınırları, biriktirme süreleri). Bilinmeyen bir
  anahtar açılışta hata verir. Çoğu `/ayarlar` ile Telegram'dan da değiştirilebilir.
- **Prompt'lar ve önem rubriği:** `src/newsbot/llm/prompts.py`.
- **Gizli bilgiler:** `.env` (bkz. `.env.example`).

Prompt, model ya da bölüm tanımı değiştirdiğinizde `newsbot eval` çalıştırın. Altın set
`tests/fixtures/golden_set.jsonl` içindedir (biçimi `src/newsbot/evaluation.py` başında); gerçek haberlerden
yeni etiketli örnekler ekleyerek büyütün.

### Kaynaklar hakkında

- Anthropic'in resmi feed'i yok; Anthropic kaynakları gayriresmi bir kopyadan (GitHub'daki `Olshansk/rss-feeds`)
  okunur. Kopya 6 saat çekilemezse yöneticiye uyarı gider; haberler HN ve Techmeme üzerinden yine yakalanır.
- CNCF, Docker ve OpenSSF blogları otomatik istemcilere HTTP 403 dönüyor; kayıtları `enabled: false` ile durur.
- Reddit girişsiz botları engeller; TLDR gibi bültenler sayı başına tek kayıt verdiği için kullanılmaz.
- GitHub sürüm feed'leri yalnızca son 10 kaydı tutar; sık sürüm çıkan depolar saatte bir çekilir.

## Botu değiştirme

Botun kullanıcı adı değiştirilemez; yeni ad için yeni bot gerekir. Gazete ve veritabanı aynen kalır:

1. [@BotFather](https://t.me/BotFather) → `/newbot` ile yeni botu açın.
2. Yeni botu gruba yönetici olarak ekleyin (konuları yönet, mesaj sil, sabitle, üyeleri kısıtla, grup
   bilgilerini değiştir). `newsbot invite` yeni token ile çalıştırıldığında hazır linki yazar.
3. Sunucuda `.env` içindeki `TELEGRAM_BOT_TOKEN` değerini değiştirip `docker compose up -d` çalıştırın. Bot
   açılışta token'ın başka bir bota ait olduğunu görür ve bota bağlı durumu (güncelleme sırası, tanıtım
   mesajı, yönetici önbelleği) sıfırlar.
4. `newsbot intro` ve `newsbot brand`: tanıtım yeni botla yeniden gönderilip sabitlenir, ad, logo ve sohbet
   içi arama ayarlanır. Eski botun sabitlediği tanıtımı ve eski botu gruptan kaldırın.
5. Üyeler yeni bota bir kez `/start` yazmalı; yazmayanlara takip bildirimi ve uzun okuma gidemez (grup
   etkilenmez).

## Sunucuya kurulum (Docker Compose)

```bash
sudo mkdir -p /opt/newsbot && cd /opt/newsbot
git clone https://github.com/mustafaaltekin16/telegram-new-bot.git .
cp .env.example .env && chmod 600 .env       # değerleri doldurun
mkdir -p data && sudo chown 10001:10001 data # konteyner kullanıcısı yazabilmeli
docker compose up -d --build
docker compose logs -f                        # JSON log
docker compose exec newsbot python -m newsbot status
```

- Güncelleme: `git pull && docker compose up -d --build`. Veritabanı göçleri açılışta uygulanır; her göçten
  önce `data/backups/pre-migration-vN.db` yedeği alınır.
- Yedek: her gece `data/backups/` altına alınır, son 7 gün tutulur.
- Gelen port gerekmez; süreç yalnızca dışarıya HTTPS bağlantısı açar.
- 1 GB RAM'li bir makinede 2 GB swap ekleyin.

**Oracle Always Free notu:** boşta sayılan ücretsiz makineler Oracle tarafından geri alınabilir ve hesaplar
uyarısız kapatılabilir. Kod sunucuya bağlı değildir: `data/` klasörünü taşıyıp aynı komutlarla başka bir makinede
ya da `newsbot once` ile zamanlanmış bir işte çalıştırabilirsiniz.

## Hata durumlarında davranış

| Durum | Davranış |
|---|---|
| Kaynak çekilemiyor | Diğer kaynaklar etkilenmez; aralık katlanarak yeniden denenir, uzun sürerse yöneticiye mesaj gider. |
| Gemini kotası bitti / 429 | Haberler kuyrukta bekler, hiçbiri düşmez. Seçilmiş haber 3 saat içinde yazılamazsa kaynak dilindeki başlık ve linkle gider; duyuruluk haber iki döngüden fazla bekletilmez. |
| Model geçersiz çıktı verdi | Grup ikiye bölünerek sınırlı sayıda yeniden denenir; sınıflanamayan haber kenara alınır. |
| Telegram 429 | Telegram'ın istediği süre kadar tüm gönderim durur, sıra bozulmaz. |
| Süreç gönderim sırasında çöktü | O mesaj yeniden gönderilmez (çift paylaşım olmaz), yöneticiye bildirilir. Duyuru ve özet o haber için kaynağa link verir. |
| Bot gruptan çıkarıldı, yetkisi alındı ya da konu silindi | Gönderim 1 saat duraklar, mesajlar kuyrukta kalır, yöneticiye bildirilir. |
| Bölümün konusu tanımlı değil | Haber Manşet'e (yoksa Sohbet'e) düşer, yöneticiye uyarı gider; `newsbot setup-forum` konuyu oluşturur. |
| Bir üye botu engellemiş ya da bota hiç yazmamış | Yalnızca ona giden özel mesaj düşer; grup gönderimi etkilenmez. |
| Uzun okuma yazarı (ya da Telegraph) çalışmıyor | Gönderi uzun okuma kutusu olmadan, bekletilmeden gider. |
| Gönderi 4096 karaktere sığmıyor | Önce uzun okumanın son bölümleri, sonra uzun okuma kutusu, en son detay maddeleri kısaltılır. |
| Botun mesaj silme yetkisi yok | Servis bildirimleri ve grupta yazılan komutlar grupta kalır; başka bir şey etkilenmez. |
| Linkler'deki kart geri alınamadı (silinemedi) | Üyeye "biraz sonra yeniden deneyin" denir; kart ve paylaşım olduğu gibi kalır. |
| Kapak görseli çizilemedi ya da gönderilemedi | Özet görselsiz, düz metin olarak gider. |
| Zengin mesaj kabul edilmedi | Uzun okuma klasik biçimli metin olarak gönderilir. |
| Bot grup fotoğrafını değiştiremiyor | Logo kurucuya dosya olarak gönderilir; elle ayarlanır. |

## Testler

```bash
.venv/Scripts/python -m pytest
.venv/Scripts/python -m ruff check src tests
```

Testler ağ kullanmaz: sahte kaynaklar, sahte LLM, sahte Telegram ve elle ilerletilen saatle birkaç günlük akış
uçtan uca oynatılır. Aynı denetimler her push ve pull request'te GitHub Actions'ta da çalışır, ayrıca Docker
imajının derlendiği doğrulanır.

## Sonraki adımlar

- Tepkilere göre otomatik eşik ve kaynak ağırlığı önerileri.
- Bölüm bazında kişisel abonelik (takip bildirimlerinin bölüme göre süzülmesi) ve haftalık kişisel özet.
- 2. dalga kaynaklar (`anthropics/skills` commit'leri, Hugging Face trend modeller, AWS What's New, HashiCorp,
  Grafana, OpenTelemetry, Next.js, Angular, Django, FastAPI…).

## Katkı

Katkılar pull request ile gelir. Başlamadan önce [CONTRIBUTING.md](CONTRIBUTING.md) dosyasını okuyun: herkes
kendi test botu ve grubuyla çalışır, yayındaki bot yerelde çalıştırılmaz.

## Lisans

[MIT](LICENSE). `src/newsbot/assets/fonts/` altındaki yazı tipleri SIL Open Font License 1.1 ile lisanslıdır.
