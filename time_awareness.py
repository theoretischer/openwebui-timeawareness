"""
title: Time Awareness
author: openwebui-timeawareness
author_url: https://github.com/openwebui-timeawareness
version: 1.0.0
required_open_webui_version: 0.5.0
"""

import logging
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"
DEFAULT_TIMEZONE = "UTC"
MAX_TIMELINE_MESSAGES = 50
TIMELINE_PREVIEW_CHARS = 60


class Filter:
    """Injects current time and per-message timestamps into the system prompt.

    The model receives two pieces of temporal context on every turn:

      1. The current wall-clock time (auto-detected from the user's timezone
         that Open WebUI already collects on login).
      2. A chronological "Conversation timeline" listing each past message
         with its real timestamp, fetched from Open WebUI's chat_message table.

    Both are appended to the existing system message (or a new one is created
    if the chat has none). They survive page reloads because the model only
    re-reads the prompt on each turn; the timestamps themselves are stored in
    the Open WebUI database and are looked up fresh on every inlet() call.
    """

    class Valves(BaseModel):
        priority: int = Field(
            default=0,
            description="Lower runs first; standard filters use 0.",
        )
        inject_current_time: bool = Field(
            default=True,
            description="Add the current wall-clock time to the system prompt.",
        )
        inject_message_timeline: bool = Field(
            default=True,
            description="Add a timeline of past message timestamps.",
        )
        time_format: str = Field(
            default=TIME_FORMAT,
            description="strftime format string for displayed timestamps.",
        )
        default_timezone: str = Field(
            default=DEFAULT_TIMEZONE,
            description="Fallback IANA timezone if the user has none configured.",
        )
        max_timeline_messages: int = Field(
            default=MAX_TIMELINE_MESSAGES,
            description="Hard cap on past messages listed in the timeline.",
        )
        timeline_preview_chars: int = Field(
            default=TIMELINE_PREVIEW_CHARS,
            description="Characters of each past message to include as preview.",
        )

    class UserValves(BaseModel):
        enabled: bool = Field(
            default=True,
            description="Turn time awareness on for this chat.",
        )

    def __init__(self):
        self.valves = self.Valves()
        self.toggle = True
        # Clock icon (Lucide). Inlined as base64 to keep the filter
        # self-contained — the docs prefer hosted URLs for big icons, but
        # 344 chars is well below any payload-bloat threshold.
        self.icon = (
            "data:image/svg+xml;base64,"
            "PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoPSIyNCIg"
            "aGVpZ2h0PSIyNCIgdmlld0JveD0iMCAwIDI0IDI0IiBmaWxsPSJub25lIiBzdHJva2U9"
            "ImN1cnJlbnRDb2xvciIgc3Ryb2tlLXdpZHRoPSIyIiBzdHJva2UtbGluZWNhcD0icm91"
            "bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiPjxjaXJjbGUgY3g9IjEyIiBjeT0iMTIi"
            "IHI9IjEwIi8+PHBvbHlsaW5lIHBvaW50cz0iMTIgNiAxMiAxMiAxNiAxNCIvPjwvc3ZnPg=="
        )

    async def inlet(
        self,
        body: dict,
        __metadata__: Optional[dict] = None,
        __user__: Optional[dict] = None,
    ) -> dict:
        user_valves = self._user_valves(__user__)
        if user_valves is not None and not getattr(user_valves, "enabled", True):
            return body

        metadata = __metadata__ or {}
        tz_name = self._resolve_timezone(metadata)
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            tz = ZoneInfo(DEFAULT_TIMEZONE)
            tz_name = DEFAULT_TIMEZONE

        now = datetime.now(tz)
        now_str = now.strftime(self.valves.time_format)

        blocks = []
        if self.valves.inject_current_time:
            blocks.append(f"The current time is: {now_str}.")

        if self.valves.inject_message_timeline:
            timeline = await self._build_timeline(body, metadata, tz_name)
            if timeline:
                blocks.append(timeline)

        blocks.append(
            "Use the timestamps above to reason about when each message was "
            "sent. When the user asks about something that happened earlier, "
            "later, or 'now', refer to this temporal context."
        )

        time_block = "\n\n# Temporal Awareness\n" + "\n\n".join(blocks)

        body.setdefault("messages", [])
        body["messages"] = self._append_to_system(body["messages"], time_block)
        return body

    async def outlet(self, body: dict, __metadata__: Optional[dict] = None) -> dict:
        return body

    def _user_valves(self, __user__: Optional[dict]):
        if not __user__:
            return None
        return __user__.get("valves")

    def _resolve_timezone(self, metadata: dict) -> str:
        variables = metadata.get("variables") or {}
        tz = variables.get("{{CURRENT_TIMEZONE}}")
        if tz and tz not in ("Unknown", "", None):
            try:
                ZoneInfo(tz)
                return tz
            except ZoneInfoNotFoundError:
                pass

        try:
            ZoneInfo(self.valves.default_timezone)
            return self.valves.default_timezone
        except ZoneInfoNotFoundError:
            return DEFAULT_TIMEZONE

    def _append_to_system(self, messages: list, addition: str) -> list:
        for i, msg in enumerate(messages):
            if msg.get("role") == "system":
                messages[i] = self._append_text(msg, addition)
                return messages
        messages.insert(0, {"role": "system", "content": addition.strip()})
        return messages

    def _append_text(self, message: dict, addition: str) -> dict:
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = content + addition
        elif isinstance(content, list):
            content.append({"type": "text", "text": addition})
        else:
            message["content"] = addition
        return message

    async def _build_timeline(self, body: dict, metadata: dict, tz_name: str) -> str:
        chat_id = metadata.get("chat_id")
        if not chat_id or isinstance(chat_id, str) and chat_id.startswith(("local:", "channel:")):
            return ""

        try:
            from open_webui.models.chats import Chats
        except Exception as exc:
            log.debug("Time Awareness: open_webui.models.chats import failed: %s", exc)
            return ""

        try:
            messages_map = await Chats.get_messages_map_by_chat_id(chat_id)
        except Exception as exc:
            log.debug("Time Awareness: timeline DB lookup failed for chat %s: %s", chat_id, exc)
            return ""

        if not messages_map:
            return ""

        ordered = sorted(
            (m for m in messages_map.values() if isinstance(m, dict) and m.get("timestamp")),
            key=lambda m: m["timestamp"],
        )
        if not ordered:
            return ""

        if self.valves.max_timeline_messages and len(ordered) > self.valves.max_timeline_messages:
            ordered = ordered[-self.valves.max_timeline_messages :]

        tz = ZoneInfo(tz_name)
        lines = ["Conversation timeline (each turn's real timestamp, oldest first):"]
        for m in ordered:
            ts = datetime.fromtimestamp(m["timestamp"], tz=tz).strftime(self.valves.time_format)
            role = m.get("role", "?")
            preview = self._extract_text(m.get("content", ""))[: self.valves.timeline_preview_chars]
            preview = preview.replace("\n", " ").strip()
            if not preview:
                preview = "(empty)"
            lines.append(f"- [{ts}] {role}: {preview}")
        return "\n".join(lines)

    @staticmethod
    def _extract_text(content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") in ("text", "input_text"):
                        parts.append(item.get("text", ""))
                    elif item.get("type") in ("image_url", "input_image"):
                        parts.append("[image]")
            return "".join(parts)
        return ""