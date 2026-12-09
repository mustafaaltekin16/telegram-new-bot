# Katkı rehberi

Bu belge projede birlikte çalışmanın kurallarını anlatır. Botun ne yaptığı ve nasıl kurulduğu
[README.md](README.md) içinde, kodun yapısı [docs/MIMARI.md](docs/MIMARI.md) içindedir.

## İlk kurulum

1. Repoyu klonlayın ve sanal ortamı kurun:

   ```bash
   git clone https://github.com/mustafaaltekin16/telegram-new-bot.git && cd telegram-new-bot
   python -m venv .venv
   .venv/Scripts/python -m pip install -e ".[dev]"   # Linux/macOS: .venv/bin/python
   ```

2. **Kendi test ortamınızı açın.** Herkes kendi botu, grubu ve anahtarıyla çalışır:
   - [@BotFather](https://t.me/BotFather) ile kendinize bir **test botu** oluşturun.
   - Kendinize konuları açık bir **test grubu** açın, botu `newsbot invite` ile ekleyin.
   - [Google AI Studio](https://aistudio.google.com/)'dan kendi **Gemini API anahtarınızı** alın.
   - `.env.example` dosyasını `.env` olarak kopyalayıp bu değerleri yazın.

3. Testleri çalıştırın: `.venv/Scripts/python -m pytest`

## Yayındaki bota dokunmayın

- Canlı botun token'ını ve grubunu yerelde **kullanmayın**. Aynı botu aynı anda yalnızca bir süreç dinleyebilir:
  ikinci bir `newsbot run` hem sunucudaki süreci bozar (Telegram HTTP 409) hem de ayrı veritabanı yüzünden
  haberleri iki kez paylaşır.
- Denemeleri `--dry-run` ile ve ayrı bir veri klasörüyle yapın; `--dry-run` Telegram'a göndermez ama
  veritabanını günceller:

  ```bash
  DATA_DIR=data-deneme .venv/Scripts/python -m newsbot run --dry-run
  ```

- Sunucuya kurulum (deploy) yalnızca repo sahibi tarafından, `main` dalından yapılır.

## Gizli bilgiler

- `.env`, `data/` (veritabanı, yedekler) ve token içeren hiçbir dosya repoya girmez; `.gitignore` bunları dışlar.
- Testlerde, örneklerde ve issue'larda gerçek token, API anahtarı, grup id'si (`-100…`) ya da kullanıcı id'si
  kullanmayın; testlerdeki `-1001234567890` gibi sahte değerleri kullanın.
- Yanlışlıkla bir anahtar push edildiyse silmek yetmez: anahtarı hemen BotFather / AI Studio'dan yenileyin
  ve repo sahibine haber verin.

## Çalışma akışı

1. Her iş için bir issue açın ya da var olanı üstlenin.
2. `main`'den dal açın: `ozellik/kisa-ad`, `duzeltme/kisa-ad`, `kaynak/kisa-ad`, `belge/kisa-ad`.
3. Küçük, tek konulu commit'ler atın. Mesajı emir kipinde, kısa yazın:
   `Telegram kanal adaptörüne önbellek ekle`, `Günün Özeti'nde boş bölüm hatasını düzelt`.
4. Pull request açın; şablondaki kontrol listesini doldurun. CI (lint, testler, Docker derlemesi) geçmeden
   ve en az bir kişi onaylamadan birleştirilmez.
5. Birleştirme "Squash and merge" ile yapılır; dal sonra silinir.

## Kod kuralları

- Python 3.12, asenkron kod (`asyncio`, `httpx`, `aiogram`).
- Lint: `ruff check src tests` (kurallar `pyproject.toml` içinde). Satır uzunluğu en fazla 120.
- Kod yorumları, log mesajları ve kullanıcıya giden metinler Türkçedir. LLM talimatları
  (`src/newsbot/llm/prompts.py`) İngilizcedir; küçük model İngilizce talimatı daha tutarlı izler.
- Saf mantığı (puanlama, biçimlendirme, normalleştirme) G/Ç'den ayrı tutun; böylece ağsız test edilebilir.
- Zaman için doğrudan `datetime.now()` kullanmayın, `clock.py` üzerinden alın; testler saati elle ilerletir.

## Testler

- Testler ağ kullanmaz: sahte kaynaklar, sahte LLM, sahte Telegram (`tests/conftest.py`).
- Davranış değiştiren her PR bir test ekler ya da günceller.
- **Prompt, model ya da bölüm tanımı** değiştiyse `newsbot eval` çalıştırın ve sonucu PR'a yazın. Altın set
  `tests/fixtures/golden_set.jsonl` içindedir; gerçek haberlerden yeni etiketli örnekler eklemek her zaman
  iyi bir katkıdır.

## Veritabanı değişiklikleri

- Şemayı değiştirmek için `src/newsbot/migrations/` altına sıradaki numarayla yeni bir dosya ekleyin
  (`007_ad.sql`). Mevcut göç dosyalarını **asla** değiştirmeyin; sunucudaki veritabanı onları uygulamış durumda.
- Göçler açılışta uygulanır ve her göçten önce otomatik yedek alınır.

## Kaynak eklemek

`config/sources.yaml` dosyasına kayıt eklemek kod gerektirmeyen en kolay katkıdır. Alanların anlamı dosyanın
başında. Eklemeden önce `newsbot collect --dry-run` ile kaynağın çekildiğini doğrulayın ve PR'a çıktıyı ekleyin.

## Maliyet

Proje aylık sıfır maliyetle çalışacak şekilde tasarlandı (ücretsiz sunucu, Gemini ücretsiz katmanı). Günlük
LLM istek sayısını artıran bir değişiklik öneriyorsanız PR'da tahmini etkisini belirtin.
