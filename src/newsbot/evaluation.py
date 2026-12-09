"""Altın set değerlendirmesi: prompt ya da model değiştiğinde triage'ın kalibrasyonunu ölçer.

Dosya biçimi (JSONL), satır başına bir etiketli haber:
  {"title": "...", "snippet": "...", "source": "OpenAI", "relevant": true, "min": 8, "max": 10,
   "event_type": "major_release", "section": "ai_models"}
`event_type` ve `section` isteğe bağlıdır. İlgisiz haberler için yalnızca "relevant": false yeterlidir.
"""

from __future__ import annotations

import json
from pathlib import Path

from .llm.client import LLMError
from .llm.prompts import build_triage_system
from .llm.schemas import triage_schema
from .pipeline import Context


async def run_eval(ctx: Context, path: Path) -> int:
    if ctx.llm is None:
        print("GEMINI_API_KEY tanımlı değil.")
        return 1
    if not path.exists():
        print(f"Altın set bulunamadı: {path}\nBiçim için newsbot/evaluation.py dosyasının başına bakın.")
        return 1

    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    size = ctx.app.scoring.triage_batch_size
    results: dict[int, object] = {}
    for start in range(0, len(cases), size):
        chunk = cases[start : start + size]
        payload = {
            "RECENT_STORIES": [],
            "ITEMS": [
                {
                    "id": f"I{start + offset}",
                    "source": case.get("source", ""),
                    "title": case["title"],
                    "snippet": case.get("snippet", "")[:400],
                }
                for offset, case in enumerate(chunk)
            ],
        }
        try:
            batch = await ctx.llm.generate(
                "eval",
                build_triage_system(ctx.app),
                json.dumps(payload, ensure_ascii=False),
                triage_schema(ctx.app.section_ids),
            )
        except LLMError as exc:
            print(f"Değerlendirme yarıda kaldı: {exc}")
            return 1
        for item in batch.items:
            if item.id[1:].isdigit():
                results[int(item.id[1:])] = item

    passed = 0
    for index, case in enumerate(cases):
        result = results.get(index)
        problems = []
        if result is None:
            problems.append("yanıt yok")
        else:
            expected_relevant = case.get("relevant", True)
            # Düşük değerli bir haberi (beklenen en yüksek puan <= 4) modelin "ilgisiz" sayması da
            # kabul edilir: iki sonuç da haberin paylaşılmaması demektir.
            dropped_low_value = expected_relevant and not result.relevant and case.get("max", 10) <= 4
            if dropped_low_value:
                passed += 1
                continue
            if result.relevant != expected_relevant:
                problems.append(f"relevant={result.relevant}, beklenen {expected_relevant}")
            if expected_relevant and not case.get("min", 1) <= result.importance <= case.get("max", 10):
                problems.append(f"puan {result.importance}, beklenen {case.get('min', 1)}-{case.get('max', 10)}")
            if case.get("event_type") and result.event_type.value != case["event_type"]:
                problems.append(f"olay {result.event_type.value}, beklenen {case['event_type']}")
            if expected_relevant and case.get("section") and result.section != case["section"]:
                problems.append(f"bölüm {result.section}, beklenen {case['section']}")
        if problems:
            print(f"HATALI  {case['title'][:80]}\n        {'; '.join(problems)}")
        else:
            passed += 1
    print(f"\n{passed} / {len(cases)} doğru")
    return 0 if passed == len(cases) else 2
