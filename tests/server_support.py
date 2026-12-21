"""Isolated settings for offline runtime and application regression tests."""
from pathlib import Path
from types import SimpleNamespace

from umamusume_agent.config import config


# Fixed public IDs and independent credentials for the offline clients.
TOKEN_A = "11" * 32
TOKEN_B = "22" * 32
USER_A = "02d449a3-1fbb-867c-8f35-2e9968a79e3e"
USER_B = "9f72ea0c-f495-86e3-866c-787f705186df"
AUTH_A = {"X-User-Token": TOKEN_A}
AUTH_B = {"X-User-Token": TOKEN_B}


def test_settings(root: Path | None = None, **overrides):
    values = {name: getattr(config, name) for name in dir(config) if name.isupper()}
    values.update(
        ROLEPLAY_LLM_MODEL_API_KEY="offline-test",
        ROLEPLAY_LLM_MODEL_BASE_URL="https://llm.example.test/v1",
        ROLEPLAY_LLM_MODEL_NAME="test-model",
        API_ACCESS_KEY="",
        API_RATE_LIMIT_ENABLED=False,
        ENABLE_TTS=False,
        LLM_JSON_ENABLED=True,
        LLM_JSON_OUTPUT_MODE="auto",
        DIALOGUE_COMPACTION_ENABLED=False,
        LLM_REQUEST_DIAGNOSTICS_ENABLED=True,
    )
    if root is not None:
        root = root.resolve()
        values.update(
            OUTPUTS_DIRECTORY=str(root / "outputs"),
            DIALOGUE_HISTORY_DIRECTORY=str(root / "dialogue"),
            DIRECTOR_HISTORY_DIRECTORY=str(root / "director"),
            CHARACTERS_DIRECTORY=str(root / "characters"),
        )
    values.update(overrides)
    return SimpleNamespace(**values)


# Imported by multiple test modules as a settings factory.
test_settings.__test__ = False
