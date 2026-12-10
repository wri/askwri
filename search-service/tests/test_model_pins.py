"""The Python side's model pins: one class, one effort.

The app tier's registry is `src/config/models.ts`. This service has no shared
import of it (separate process, separate runtime), so its pins live in
`app/config.py` and this test is the guard that they stay on the GPT-6 class:
an OpenAI id that is not a 6-class model is a migration leftover, not a choice.

The second test guards the failure that switching to a 6-class model causes if
the effort is left off: a reasoning model rejects `temperature` and spends
reasoning tokens out of every budget (measured 2026-11-27: 18.9s vs 1.98s on
the translate shape, and a hard 400 on the understanding sidecar's temp-0 one).
"""
import re
from pathlib import Path

from app.config import get_settings

ROOT = Path(__file__).resolve().parents[1]
OPENAI_PIN_FIELDS = (
    "query_translation_model",
    "query_understanding_llm_model",
    "worker_llm_model",
)


def test_openai_pins_are_gpt6_class():
    settings = get_settings()
    for field in OPENAI_PIN_FIELDS:
        model = getattr(settings, field)
        assert re.fullmatch(r"gpt-6(\.[0-9]+)?-[a-z]+", model), (
            f"{field}={model!r} is not a GPT-6 class id"
        )


def test_every_openai_call_declares_its_effort():
    for path in (
        "app/query_translate.py",
        "app/understanding_llm.py",
        "worker/llm.py",
    ):
        src = (ROOT / path).read_text(encoding="utf-8")
        calls = src.count("chat.completions.create")
        declared = src.count('reasoning_effort="none"')
        assert calls == declared, (
            f"{path}: {calls} call(s) but {declared} reasoning_effort"
        )


def test_parser_routes_name_the_same_model():
    """The stamp records parse_model; the worker calls parse_openrouter_model.
    They must be one model, or rows would name a model the worker never called."""
    s = get_settings()
    assert re.fullmatch(r"claude-sonnet-\d+(-\d+)?", s.parse_model), s.parse_model
    expected = "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", s.parse_model)
    assert s.parse_openrouter_model == expected


def test_batch_route_names_the_parser_model():
    """The batch route is the same model as the real-time route; a ':batch'
    suffix (if OpenRouter needs one, probe 5.4) is the only allowed difference."""
    from app.config import Settings
    s = Settings()
    assert s.parse_batch_route.split(":")[0] == s.parse_openrouter_model
