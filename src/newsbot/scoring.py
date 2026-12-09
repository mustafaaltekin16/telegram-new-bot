"""Son puan ve anlık bildirim kapısı. Saf fonksiyonlar; veritabanı ve saat bilmez.

Model yalnızca rubrik puanı ve olay tipi verir. Bildirim kararı burada, belirlenimci
kurallarla verilir; böylece küçük modelin tek başına verdiği yüksek puan bildirim üretemez.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ScoringConfig


@dataclass(frozen=True)
class ScoreInputs:
    llm_score: int
    event_type: str
    source_groups: int  # hikâyeyi bildiren bağımsız kaynak grubu sayısı
    hn_points: int
    hf_upvotes: int
    best_max_score: int  # hikâyeye bağlı kaynakların en yüksek puan tavanı
    has_tier1: bool
    age_hours: float
    no_instant: bool


@dataclass(frozen=True)
class ScoreResult:
    final: int
    breakdown: dict


def final_score(inputs: ScoreInputs, cfg: ScoringConfig) -> ScoreResult:
    corroboration = 2 if inputs.source_groups >= 3 else 1 if inputs.source_groups == 2 else 0
    traction = 1 if inputs.hn_points >= cfg.hn_points_boost or inputs.hf_upvotes >= cfg.hf_upvotes_boost else 0
    boost = min(corroboration + traction, cfg.boost_max)
    cap = min(inputs.best_max_score, cfg.event_caps.get(inputs.event_type, 10))
    final = max(1, min(inputs.llm_score + boost, cap, 10))
    return ScoreResult(
        final=final,
        breakdown={
            "llm": inputs.llm_score,
            "corroboration": corroboration,
            "traction": traction,
            "boost": boost,
            "cap": cap,
            "final": final,
        },
    )


def instant_gate(final: int, inputs: ScoreInputs, cfg: ScoringConfig) -> tuple[bool, str]:
    """Hikâyenin anlık bildirime uygun olup olmadığını ve reddedilme nedenini döner.
    Günlük üst sınır ve bekleme süresi burada değil, yönlendirmede uygulanır."""
    if final < cfg.instant_threshold:
        return False, "score_below_threshold"
    if inputs.event_type not in cfg.instant_event_types:
        return False, "event_type_not_eligible"
    if not (inputs.has_tier1 or inputs.source_groups >= 2):
        return False, "not_corroborated"
    if inputs.age_hours > cfg.instant_max_age_hours:
        return False, "too_old"
    if inputs.no_instant:
        return False, "no_instant_flag"
    return True, "eligible"
