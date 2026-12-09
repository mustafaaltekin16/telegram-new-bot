from dataclasses import replace

from newsbot.config import ScoringConfig
from newsbot.scoring import ScoreInputs, final_score, instant_gate

CFG = ScoringConfig()
BASE = ScoreInputs(
    llm_score=9, event_type="major_release", source_groups=1, hn_points=0, hf_upvotes=0,
    best_max_score=10, has_tier1=True, age_hours=1.0, no_instant=False,
)


def test_score_without_signals_equals_llm_score():
    assert final_score(BASE, CFG).final == 9


def test_corroboration_and_traction_boost_is_capped_at_two():
    inputs = replace(BASE, llm_score=6, source_groups=3, hn_points=900)
    result = final_score(inputs, CFG)
    assert result.breakdown["boost"] == 2
    assert result.final == 8


def test_two_groups_add_one():
    assert final_score(replace(BASE, llm_score=6, source_groups=2), CFG).final == 7


def test_source_max_score_caps_final():
    assert final_score(replace(BASE, llm_score=10, best_max_score=7), CFG).final == 7


def test_event_type_caps_opinion_and_business():
    assert final_score(replace(BASE, llm_score=10, event_type="opinion_or_discussion"), CFG).final == 6
    assert final_score(replace(BASE, llm_score=10, event_type="business_news"), CFG).final == 7


def test_final_never_exceeds_ten():
    assert final_score(replace(BASE, llm_score=10, source_groups=3), CFG).final == 10


def test_gate_passes_for_official_major_release():
    assert instant_gate(9, BASE, CFG) == (True, "eligible")


def test_gate_rejects_each_missing_condition():
    assert instant_gate(8, BASE, CFG)[1] == "score_below_threshold"
    assert instant_gate(9, replace(BASE, event_type="research_paper"), CFG)[1] == "event_type_not_eligible"
    assert instant_gate(9, replace(BASE, has_tier1=False), CFG)[1] == "not_corroborated"
    assert instant_gate(9, replace(BASE, age_hours=30), CFG)[1] == "too_old"
    assert instant_gate(9, replace(BASE, no_instant=True), CFG)[1] == "no_instant_flag"


def test_gate_accepts_unofficial_story_with_two_groups():
    assert instant_gate(9, replace(BASE, has_tier1=False, source_groups=2), CFG)[0]
