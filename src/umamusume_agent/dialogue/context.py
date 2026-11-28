"""Model context builders for dialogue modes."""

from __future__ import annotations

import json
from typing import Any, Sequence

from ..character import CharacterConfig
from ..config import config
from .models import CharacterReplyContext
from .protocol import (
    HIDDEN_JSON_FORMAT_REINJECTION_PROMPT,
    HIDDEN_LEGACY_FORMAT_REINJECTION_PROMPT,
    JSON_RESPONSE_FORMAT_INSTRUCTION,
    LEGACY_RESPONSE_FORMAT_INSTRUCTION,
    PLAIN_TEXT_RESPONSE_FORMAT_INSTRUCTION,
    is_json_reply_enabled,
)


def _json_history_message(message: dict[str, Any]) -> dict[str, Any]:
    """Project compact legacy replies to JSON without migrating the archive.

    Session history and checkpoint digests retain their existing representation.
    Only the two internal labels emitted by to_compact_context_message need
    conversion; validated raw model JSON must remain byte-for-byte unchanged.
    """
    if message.get("role") != "assistant":
        return message
    content = message.get("content")
    if not isinstance(content, str):
        return message
    if content.startswith("角色动作："):
        action, separator, dialogue = content[len("角色动作："):].partition("\n角色对白：")
        if not separator:
            return message
    elif content.startswith("角色对白："):
        action, dialogue = "无", content[len("角色对白："):]
    else:
        return message
    return {
        **message,
        "content": json.dumps(
            {"action": action, "dialogue": dialogue},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }


class LegacyDialogueContextBuilder:
    """Build single-character context while preserving legacy history storage."""

    def __init__(
        self,
        *,
        settings=config,
        prefix_cache_enabled: bool | None = None,
        prefix_cache_min_chars: int | None = None,
        hidden_reinjection_enabled: bool | None = None,
        hidden_reinjection_interval_messages: int | None = None,
    ):
        self.settings = settings
        self.prefix_cache_enabled = (
            settings.DIALOGUE_PREFIX_CACHE_ENABLED
            if prefix_cache_enabled is None
            else prefix_cache_enabled
        )
        self.prefix_cache_min_chars = max(
            0,
            settings.DIALOGUE_PREFIX_CACHE_MIN_CHARS
            if prefix_cache_min_chars is None
            else prefix_cache_min_chars,
        )
        self.hidden_reinjection_enabled = (
            settings.DIALOGUE_HIDDEN_FORMAT_REINJECTION_ENABLED
            if hidden_reinjection_enabled is None
            else hidden_reinjection_enabled
        )
        self.hidden_reinjection_interval_messages = max(
            0,
            settings.DIALOGUE_HIDDEN_FORMAT_REINJECTION_INTERVAL_MESSAGES
            if hidden_reinjection_interval_messages is None
            else hidden_reinjection_interval_messages,
        )
        self._roleplay_base_url = (
            settings.ROLEPLAY_LLM_MODEL_BASE_URL or ""
        ).lower()
        self._roleplay_model_name = (
            settings.ROLEPLAY_LLM_MODEL_NAME or ""
        ).lower()

    def supports_prefix_cache_provider(self) -> bool:
        if "dashscope.aliyuncs.com" in self._roleplay_base_url:
            return True
        if "bailian" in self._roleplay_base_url:
            return True
        return self._roleplay_model_name.startswith("qwen")

    def should_attach_prefix_cache(self, system_prompt: str) -> bool:
        if not self.prefix_cache_enabled:
            return False
        if not self.supports_prefix_cache_provider():
            return False
        return len(system_prompt) >= self.prefix_cache_min_chars

    def _append_history(
        self,
        messages: list[dict[str, Any]],
        history: Sequence[dict[str, Any]],
        start: int,
    ) -> None:
        interval = self.hidden_reinjection_interval_messages if self.hidden_reinjection_enabled else 0
        json_enabled = is_json_reply_enabled(self.settings)
        last_reminder_boundary = 0
        if interval and start >= interval:
            # Only a preceding user in the same interval could already have
            # consumed the reminder due at the first visible absolute index.
            boundary = start // interval
            consumed = any(history[i].get("role") == "user" for i in range(boundary * interval, start))
            last_reminder_boundary = max(0, boundary if consumed else boundary - 1)
        for index in range(start, len(history)):
            message = _json_history_message(history[index]) if json_enabled else history[index]
            boundary = index // interval if interval else 0
            if message.get("role") == "user" and boundary > last_reminder_boundary:
                # Attach to the first new user message after a boundary. Never
                # amend an earlier message when more history arrives, and keep
                # the reminder on that same message on every subsequent build.
                reminder = (
                    HIDDEN_JSON_FORMAT_REINJECTION_PROMPT
                    if json_enabled
                    else HIDDEN_LEGACY_FORMAT_REINJECTION_PROMPT
                )
                message = {
                    **message,
                    "content": f"{message['content']}\n\n{reminder}",
                }
                last_reminder_boundary = boundary
            messages.append(message)

    def build(
        self,
        *,
        character: CharacterConfig,
        history: Sequence[dict[str, Any]],
        text_only: bool = False,
        history_start: int = 0,
    ) -> CharacterReplyContext:
        json_enabled = is_json_reply_enabled(self.settings)
        response_instruction = (
            JSON_RESPONSE_FORMAT_INSTRUCTION
            if json_enabled
            else LEGACY_RESPONSE_FORMAT_INSTRUCTION
        )
        if text_only:
            response_instruction = (
                f"{response_instruction}\n{PLAIN_TEXT_RESPONSE_FORMAT_INSTRUCTION}"
            )

        system_prompt = (
            f"{character.get_system_prompt()}\n\n{response_instruction}"
        )
        system_message: dict[str, Any] = {
            "role": "system",
            "content": system_prompt,
        }
        if self.should_attach_prefix_cache(system_prompt):
            system_message["cache_control"] = {"type": "ephemeral"}

        messages = [system_message]
        self._append_history(messages, history, max(0, min(history_start, len(history))))
        return CharacterReplyContext(messages=messages)
