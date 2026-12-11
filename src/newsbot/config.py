"""Ortam değişkenleri (.env) ve YAML yapılandırması."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    telegram_bot_token: SecretStr | None = None
    # Gazetenin yayınlandığı grup ya da kanal. Eski ad (TELEGRAM_CHANNEL_ID) de kabul edilir.
    telegram_chat_id: str | None = Field(
        default=None, validation_alias=AliasChoices("telegram_chat_id", "telegram_channel_id")
    )
    admin_user_ids: str = ""  # virgülle ayrılmış Telegram kullanıcı id'leri

    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_daily_budget: int = 200
    writer_reserve: int = 30  # günlük bütçenin yazara ayrılan son bölümü; triage ve uzun okuma dokunamaz
    llm_min_interval_seconds: float = 8.0

    # Uzun okuma sayfaları (telegra.ph). Anahtar yoksa özellik kapalıdır. Sayfalar herkese açık ve
    # silinemez olduğu için yazar adı genel bir addır; kurum adı yazılmaz.
    telegraph_access_token: SecretStr | None = None
    telegraph_author_name: str = "Teknoloji Gazetesi"

    data_dir: Path = Path("data")
    config_dir: Path = Path("config")
    environment: str = "local"
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "newsbot.db"

    @property
    def admin_ids(self) -> list[int]:
        return [int(part) for part in self.admin_user_ids.split(",") if part.strip()]


class SourceConfig(BaseModel):
    id: str
    name: str
    kind: Literal["feed", "hn_algolia", "hf_papers", "cisa_kev", "github_advisories", "telegram_channel", "page"]
    url: str
    group: str  # aynı kurumun kaynakları tek "bağımsız kaynak" sayılır
    tier: Literal[1, 2] = 2
    mode: Literal["normal", "rollup"] = "normal"
    enabled: bool = True
    poll_minutes: int = 30
    max_score: int = Field(default=10, ge=1, le=10)
    daily_cap: int = 15  # günde en fazla bu kadar haber triage'a gider
    min_points: int = 0  # hn_algolia
    min_upvotes: int = 0  # hf_papers
    queries: list[str] = []  # hn_algolia; boşsa konu ayrımı olmadan yüksek puanlı hikâyeler çekilir
    ecosystems: list[str] = []  # github_advisories: yalnızca bu paket yöneticileri (npm, pip, maven...)
    lookback_days: int = Field(default=14, ge=1)  # cisa_kev: katalogdan yalnızca son günlerde eklenenler
    keywords_allow: list[str] = []  # başlıkta aranan regex'ler; boşsa hepsi geçer
    keywords_deny: list[str] = []
    allowed_link_hosts: list[str] = []  # boşsa kısıt yok
    rollup_url: str | None = None  # rollup haberinin linki
    rollup_style: Literal["releases", "list"] = "releases"  # toplu haberin başlığı: sürüm aralığı ya da kayıt listesi
    section_hint: str | None = None  # kaynağın olağan bölümü; modele ipucu olarak verilir
    # Kullanıcının eklediği kaynak güvenilir sayılmaz: hikâyenin ana linki olmaz, düzenli ifade alamaz.
    trusted: bool = True
    lang: str | None = None  # içerik dili ("tr", "en"); Türkçe kaynakta çeviri yazımı atlanabilir

    @field_validator("keywords_allow", "keywords_deny")
    @classmethod
    def _valid_regex(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            re.compile(pattern)
        return patterns

    @model_validator(mode="after")
    def _kind_requirements(self) -> "SourceConfig":
        if self.kind == "hn_algolia" and not self.queries and self.min_points < 100:
            raise ValueError(f"{self.id}: sorgusuz hn_algolia kaynağı için 'min_points' en az 100 olmalı")
        if self.kind in ("cisa_kev", "github_advisories") and self.mode != "rollup":
            raise ValueError(f"{self.id}: {self.kind} kaynağı 'mode: rollup' ile kullanılmalı")
        if self.mode == "rollup" and not self.rollup_url:
            raise ValueError(f"{self.id}: rollup kaynağı için 'rollup_url' gerekli")
        return self


TOPIC_ICON_COLORS = (7322096, 16766590, 13338331, 9367192, 16749490, 16478047)  # Telegram'ın izin verdikleri
_TAG_RE = re.compile(r"^[a-z][a-z0-9_]+$")


class SectionConfig(BaseModel):
    """Gazetenin bir bölümü: Telegram'da bir konu, sınıflandırmada bir seçenek."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str  # konu adı ve özetteki başlık
    label: str  # kısa ad
    description: str  # sınıflandırma modeline verilen tanım
    min_score: int = Field(default=6, ge=1, le=10)
    daily_cap: int = Field(default=6, ge=1)
    icon_color: int = TOPIC_ICON_COLORS[0]
    topic: str | None = None  # haberlerin düştüğü konu; yalnızca news_topics tanımlıysa

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not _TAG_RE.match(value):
            raise ValueError(f"bölüm kimliği küçük harf, rakam ve alt çizgiden oluşmalı: {value!r}")
        return value

    @field_validator("icon_color")
    @classmethod
    def _valid_color(cls, value: int) -> int:
        if value not in TOPIC_ICON_COLORS:
            raise ValueError(f"icon_color şunlardan biri olmalı: {TOPIC_ICON_COLORS}")
        return value


class ScoringConfig(BaseModel):
    # Yanlış yazılan ya da adı değişen bir ayar sessizce yok sayılmasın.
    model_config = ConfigDict(extra="forbid")

    timezone: str = "Europe/Istanbul"

    instant_threshold: int = 9
    instant_event_types: list[str] = ["major_release", "breaking_change", "security_incident"]
    instant_max_age_hours: int = 24
    instant_daily_cap: int = 3
    instant_cooldown_minutes: int = 30
    quiet_start: str = "23:30"
    quiet_end: str = "08:00"

    # Anlık akış: gün içinde eşit yayılmış LLM harcamasının en fazla bu kadar istek önüne geçilebilir.
    # Pay varken haber beklemeden sınıflandırılır ve yazılır; pay tükenince biriktirme kurallarına
    # dönülür. 0 = her zaman biriktir.
    flow_burst: int = Field(default=0, ge=0)
    post_images: bool = False  # haberin kapak görseli gönderinin üstünde büyük gösterilir
    post_buttons: bool = False  # kaynak / uzun okuma / tartışma linkleri gönderinin altında düğme olur
    follow_buttons: bool = False  # gönderinin altında "#etiket takip et" düğmesi (asistanı açar)

    # Bölüm gönderileri. Eşik ve günlük sınır bölüm başına sections.yaml'dadır.
    post_cap_bypass_score: int = 8  # bölümün günlük sınırı dolsa da bu puan ve üzeri paylaşılır
    post_max_wait_minutes: int = 180  # Türkçe metin bu sürede yazılamazsa gönderi kaynak dilindeki başlıkla gider

    # Uzun okuma (Telegraph): yalnızca önemli, kaynağa dayalı ve gövdesi yeterince uzun haberler.
    longread_min_score: int = 8
    longread_daily_cap: int = 5
    longread_min_body_chars: int = 2000
    # Uzun okuma Telegram'ın içinde gösterilir (bota özelden açılır); kapalıysa ve anahtar varsa
    # herkese açık Telegraph sayfası yayınlanır.
    longread_native: bool = False
    # Uzun okuma düğmesi grupta, yalnızca düğmeye basan kişiye görünen bir mesaj açar (yeni bir
    # Telegram özelliği; mesaj gösterilemezse bota özelden açılır).
    longread_inline: bool = False
    # Uzun okuma gönderinin içinde, detayın altında ikinci bir açılır kutu olarak durur.
    longread_in_post: bool = False

    # Konu takibi: üyenin takip ettiği kelime geçen haber paylaşılınca özelden haber verilir.
    follow_max_terms: int = 10
    follow_daily_cap: int = 20  # bir üyeye günde en fazla bu kadar takip bildirimi

    welcome_members: bool = False  # gruba katılan üyeye Sohbet konusunda kısa bir karşılama
    # Grubun katılım / ayrılma / sabitleme / konu düzenleme bildirimleri anında silinir.
    clean_service_messages: bool = False
    # Grupta yazılan bot komutuna verilen "asistanda yapalım" yanıtı ve komut bu kadar dakika sonra silinir.
    group_hint_cleanup_minutes: int = Field(default=60, ge=1, le=1440)

    # Üyelerin paylaştığı linkler ("Üyelerden" konusu): bot her linki okuyup kısa bir yorum yazar.
    share_daily_cap_per_user: int = 5  # bir üyenin günde yorumlanan link sayısı
    share_daily_cap: int = 25  # tüm üyeler için günlük üst sınır (LLM bütçesini korur)
    share_max_per_run: int = 3  # tek seferde en fazla bu kadar link işlenir
    share_max_wait_hours: int = 6  # LLM bu sürede kullanılamazsa link yorumsuz kalır
    # Asistana gönderilen linkin kartı Linkler konusuna kendiliğinden konur; üye bu süre içinde geri alabilir.
    # Kapalıysa özet yalnızca üyeye gider ve "Grupta paylaş" düğmesiyle paylaşılır.
    share_autopublish: bool = False
    share_undo_hours: int = Field(default=24, ge=1, le=72)
    digest_shares: int = 5  # Günün Özeti'nde listelenen üye paylaşımı sayısı

    # Günün Özeti: son 24 saatte paylaşılanların en iyileri, her biri gönderisine linkli tek satır.
    digest_size: int = 10
    digest_max_per_section: int = 4
    digest_hour: int = 9
    digest_wait_minutes: int = 10  # seçilen gönderiler henüz gönderilmediyse özet en fazla bu kadar bekler
    digest_cover: bool = False  # Günün Özeti, günün ilk haberini taşıyan bir kapak görseliyle gider

    # Haftanın Özeti: haftanın en çok beğenilen ve en yüksek puanlı haberleri, ardından "haftanın
    # haberi" anketi. weekly_weekday: 0 = Pazartesi ... 6 = Pazar.
    weekly_digest: bool = False
    weekly_weekday: int = Field(default=4, ge=0, le=6)
    weekly_hour: int = Field(default=17, ge=0, le=23)
    weekly_size: int = 8
    weekly_poll: bool = True
    rollup_hour: int = 8

    event_caps: dict[str, int] = {
        "opinion_or_discussion": 6,
        "business_news": 7,
        "tutorial_or_analysis": 7,
    }
    boost_max: int = 2
    hn_points_boost: int = 500
    hf_upvotes_boost: int = 150

    max_item_age_hours: int = 72
    bootstrap_max_age_hours: int = 24
    bootstrap_max_items: int = 5
    flood_guard_items: int = 25
    story_window_days: int = 7
    title_match_threshold: float = 0.85
    recent_stories_in_prompt: int = 80

    triage_batch_size: int = 20
    triage_min_pending: int = 8
    triage_max_wait_minutes: int = 45
    triage_tier1_wait_minutes: int = 0  # resmi kaynak haberi bu kadar bekleyince tek başına triage tetikler
    triage_max_batches_per_tick: int = 3
    writer_batch_size: int = 5
    writer_max_attempts: int = 2
    # Yazar, istek sayısını düşük tutmak için hikâyeleri biriktirir: bir grup dolunca, en eskisi bu
    # kadar bekleyince ya da önemli (Manşet) bir hikâye olunca çalışır.
    writer_max_wait_minutes: int = 0

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


RESERVED_TOPIC_KEYS = ("front", "shared", "chat")  # Manşet, Linkler, Sohbet


class NewsTopicConfig(BaseModel):
    """Grupta bir haber konusu. Tanımlıysa bölümler bu konularda toplanır: gruptaki konu sayısı
    azalır, sınıflandırma, bölüm eşikleri ve özet başlıkları yine bölüm bazında çalışır."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str  # Telegram'daki konu adı
    icon_color: int = TOPIC_ICON_COLORS[0]

    @field_validator("id")
    @classmethod
    def _valid_topic_id(cls, value: str) -> str:
        if not _TAG_RE.match(value) or value in RESERVED_TOPIC_KEYS:
            raise ValueError(f"geçersiz konu kimliği {value!r} (küçük harf; {RESERVED_TOPIC_KEYS} ayrılmış)")
        return value

    @field_validator("icon_color")
    @classmethod
    def _valid_topic_color(cls, value: int) -> int:
        if value not in TOPIC_ICON_COLORS:
            raise ValueError(f"icon_color şunlardan biri olmalı: {TOPIC_ICON_COLORS}")
        return value


class AppConfig(BaseModel):
    sources: list[SourceConfig]
    scoring: ScoringConfig
    sections: list[SectionConfig]
    tags: list[str] = []  # modelin seçebileceği etiketler
    audience: str = ""  # okur kitlesinin tanımı (triage prompt'una girer)
    # Haber konuları. Boşsa her bölüm kendi konusudur; tanımlıysa her bölümün `topic` alanı bunlardan biridir.
    news_topics: list[NewsTopicConfig] = []
    # Günün özeti ve önemli duyurular. None: Manşet yok; her haber konusu kendi özetini alır, önemli
    # haberin gönderisi bildirimli gider, tanıtım ve duyurular Sohbet'e gider.
    front_topic_name: str | None = "📰 Manşet"
    shared_topic_name: str = "🔗 Üyelerden"  # üyelerin link paylaştığı, botun yorumladığı konu
    chat_topic_name: str = "💬 Sohbet"  # üyelerin serbestçe yazabildiği konu

    @model_validator(mode="after")
    def _consistent(self) -> "AppConfig":
        if not self.sections:
            raise ValueError("en az bir bölüm tanımlı olmalı")
        section_ids = [section.id for section in self.sections]
        if len(set(section_ids)) != len(section_ids):
            raise ValueError(f"tekrarlanan bölüm kimlikleri: {sorted(section_ids)}")
        topic_ids = [topic.id for topic in self.news_topics]
        if len(set(topic_ids)) != len(topic_ids):
            raise ValueError(f"tekrarlanan konu kimlikleri: {sorted(topic_ids)}")
        for section in self.sections:
            if topic_ids and section.topic not in topic_ids:
                raise ValueError(f"{section.id}: 'topic' şunlardan biri olmalı: {topic_ids}")
            if not topic_ids and section.topic:
                raise ValueError(f"{section.id}: 'topic' yalnızca news_topics tanımlıysa kullanılır")
        for source in self.sources:
            if source.section_hint and source.section_hint not in section_ids:
                raise ValueError(f"{source.id}: bilinmeyen section_hint {source.section_hint!r}")
        for tag in self.tags:
            if not _TAG_RE.match(tag):
                raise ValueError(f"geçersiz etiket {tag!r}: küçük harf, rakam ve alt çizgi kullanın")
        return self

    def source(self, source_id: str) -> SourceConfig | None:
        return self._by_id.get(source_id)

    def section(self, section_id: str | None) -> SectionConfig | None:
        return next((section for section in self.sections if section.id == section_id), None)

    def topic_key(self, section_id: str | None) -> str:
        """Bölümün haberlerinin düştüğü konunun anahtarı."""
        section = self.section(section_id)
        if section is not None and section.topic:
            return section.topic
        return section_id or ""

    @property
    def news_topic_list(self) -> list[tuple[str, str, int]]:
        """Haber konuları sırasıyla: (anahtar, ad, simge rengi)."""
        if self.news_topics:
            return [(topic.id, topic.name, topic.icon_color) for topic in self.news_topics]
        return [(section.id, section.name, section.icon_color) for section in self.sections]

    def topic_sections(self, key: str) -> list[str]:
        return [section.id for section in self.sections if self.topic_key(section.id) == key]

    @property
    def home_topic_name(self) -> str:
        """Tanıtımın ve duyuruların gittiği konu: Manşet, yoksa Sohbet."""
        return self.front_topic_name or self.chat_topic_name

    @property
    def section_ids(self) -> tuple[str, ...]:
        return tuple(section.id for section in self.sections)

    @property
    def _by_id(self) -> dict[str, SourceConfig]:
        return {source.id: source for source in self.sources}

    @property
    def enabled_sources(self) -> list[SourceConfig]:
        return [source for source in self.sources if source.enabled]


def _read_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_config(config_dir: Path) -> AppConfig:
    sources_raw = _read_yaml(config_dir / "sources.yaml")
    sources = [SourceConfig(**entry) for entry in sources_raw.get("sources", [])]
    ids = [source.id for source in sources]
    duplicates = {source_id for source_id in ids if ids.count(source_id) > 1}
    if duplicates:
        raise ValueError(f"sources.yaml: tekrarlanan kaynak id'leri: {sorted(duplicates)}")

    scoring_path = config_dir / "scoring.yaml"
    scoring_raw = _read_yaml(scoring_path) if scoring_path.exists() else {}
    sections_raw = _read_yaml(config_dir / "sections.yaml")
    return AppConfig(
        sources=sources,
        scoring=ScoringConfig(**scoring_raw),
        sections=[SectionConfig(**entry) for entry in sections_raw.get("sections", [])],
        news_topics=[NewsTopicConfig(**entry) for entry in sections_raw.get("news_topics", [])],
        tags=sections_raw.get("tags", []),
        audience=" ".join(str(sections_raw.get("audience", "")).split()),
        **{key: sections_raw[key] for key in ("front_topic_name", "shared_topic_name", "chat_topic_name") if key in sections_raw},
    )
