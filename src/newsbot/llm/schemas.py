"""LLM çıktı şemaları. API metin uzunluğu kısıtlarını uygulamadığı için uzunluklar kodda kesilir."""

from __future__ import annotations

from enum import Enum
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, create_model


class EventType(str, Enum):
    major_release = "major_release"
    minor_release = "minor_release"
    breaking_change = "breaking_change"
    security_incident = "security_incident"
    research_paper = "research_paper"
    tool_or_repo = "tool_or_repo"
    tutorial_or_analysis = "tutorial_or_analysis"
    business_news = "business_news"
    opinion_or_discussion = "opinion_or_discussion"
    other = "other"


class TriageItem(BaseModel):
    # Alan sırası bilinçli: model önce gerekçeyi yazar, puanı sonra verir.
    id: str
    relevant: bool
    event_type: EventType
    section: str  # yapılandırmadaki bölümlerden biri; istek şemasında enum olarak daraltılır
    # Uzunluk kısıtı bilinçli olarak yok: fazladan bir etiket tüm grubu geçersiz kılmasın, kodda kesilir.
    tags: list[str] = []
    same_story_as: str = ""  # "S<id>", bu gruptaki daha önceki bir "I<n>" ya da boş
    reason: str
    importance: int = Field(ge=1, le=10)


class TriageBatch(BaseModel):
    items: list[TriageItem]


@lru_cache(maxsize=8)
def triage_schema(section_ids: tuple[str, ...]) -> type[TriageBatch]:
    """Bölüm alanı yapılandırmadaki kimliklerle sınırlanmış istek şeması.
    Sınıf adları aynı kalır; `TriageBatch` alt sınıfı olduğu için çağıranlar fark görmez."""
    item = create_model("TriageItem", __base__=TriageItem, section=(Literal[section_ids], ...))
    return create_model("TriageBatch", __base__=TriageBatch, items=(list[item], ...))


class WrittenItem(BaseModel):
    id: str
    tr_title: str
    tr_summary: str
    tr_details: list[str] = []  # açılır detay kutusunun maddeleri; sayı ve uzunluk kodda kesilir
    tr_why: str
    grounded: bool


class WrittenBatch(BaseModel):
    items: list[WrittenItem]


class ShareComment(BaseModel):
    """Üyenin paylaştığı link için botun yanıtı."""

    tr_title: str
    tr_summary: str
    tr_comment: str  # geliştirici açısından değerlendirme
    caveat: str = ""  # doğrulanmamış iddia, tanıtım, görüş gibi bir çekince varsa
    grounded: bool


class LongRead(BaseModel):
    """Uzun okuma sayfasının alanları. Sayfa düğümlerini ve linkleri kod kurar; model yalnızca metin döner."""

    lead: str  # 2-3 cümlelik giriş
    what_happened: list[str]  # paragraflar
    details: list[str]  # maddeler
    who_is_affected: list[str]  # paragraflar
    what_to_do: list[str]  # maddeler
    grounded: bool
