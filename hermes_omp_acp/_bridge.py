"""Hermes message conversion for the OMP ACP client."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from agent.acp_openai_bridge import (
    completion_to_stream_chunks as _hermes_completion_to_stream_chunks,
    extract_tool_calls_from_text,
    render_tool_bridge_sections,
)
from agent.redact import is_secret_field_name, redact_registered_vault_values, redact_sensitive_text

from .errors import ACPCancelledError, ACPError

_ROLE_LABELS = {
    "system": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "context": "Context",
}
_PROMPT_PREAMBLE = (
    "You are being used as the active ACP agent backend for Hermes.",
    "Use ACP capabilities to complete tasks.",
)
# ACP prompts are sent as text only, so these content parts cannot be forwarded.
_MEDIA_PART_TYPES = {
    "image", "image_url", "input_image",
    "audio", "audio_url", "input_audio",
    "file", "file_url", "input_file",
    "video", "video_url", "input_video",
}


def format_messages_as_prompt(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> str:
    sections: list[str] = [*_PROMPT_PREAMBLE]
    if accepts_tool_calls(tools, tool_choice):
        sections.extend((
            (
                "IMPORTANT: If you take an action with a Hermes tool, you MUST output tool calls using "
                "<tool_call>{...}</tool_call> blocks with JSON exactly in OpenAI function-call shape."
            ),
            "If no Hermes tool is needed, answer normally.",
            *render_tool_bridge_sections(tools, tool_choice),
        ))
    transcript: list[str] = []
    tool_names: dict[str, str] = {}
    for message in (item for item in messages if isinstance(item, dict)):
        role = str(message.get("role") or "unknown").strip().lower()
        label = _ROLE_LABELS.get(role, "Context")
        rendered = _render_message_content(message.get("content"))
        if role == "assistant":
            calls = _render_tool_calls(message.get("tool_calls"), tool_names)
            rendered = "\n".join(part for part in (rendered, *calls) if part)
        elif role == "tool":
            label += _tool_result_origin(message, tool_names)
            # An empty result still tells the model that the call completed.
            rendered = rendered or "(empty result)"
        if rendered:
            transcript.append(f"{label}:\n{rendered}")
    if transcript:
        sections.append("Conversation transcript:\n\n" + "\n\n".join(transcript))
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


def _history_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


_CREDENTIAL_HEADERS = frozenset((
    "authorization", "proxy-authorization", "api-key", "apikey", "x-api-key",
    "x-goog-api-key", "x-api-token", "x-auth-token", "x-access-token", "cookie", "set-cookie",
))


class _HistoryNumber(str):
    """A number lexeme validated by the JSON decoder."""


def _dump_history_body(value: Any) -> str:
    if isinstance(value, _HistoryNumber):
        return value
    if isinstance(value, dict):
        return "{" + ", ".join(
            json.dumps(key, ensure_ascii=False) + ": " + _dump_history_body(item) for key, item in value.items()
        ) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_dump_history_body, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def _mask_credential_field(value: Any) -> Any:
    return value if value is None or value == "" else "***"


def _redact_decoded_values(
    value: Any, *, serialized_source: bool = False, header_pairs: bool = False,
) -> Any:
    if isinstance(value, _HistoryNumber) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        number = value if isinstance(value, _HistoryNumber) else json.dumps(value)
        return value if redact_registered_vault_values(number) == number else "***"
    if isinstance(value, str):
        # Tool arguments can contain JSON strings themselves (e.g. an HTTP body).
        if value.lstrip()[:1] in ("{", "[", '"'):
            has_duplicates = False

            def collect_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                nonlocal has_duplicates
                obj = dict(pairs)
                has_duplicates |= len(obj) != len(pairs)
                return obj

            def decode(text: str) -> Any:
                return json.loads(
                    text, parse_int=_HistoryNumber, parse_float=_HistoryNumber, object_pairs_hook=collect_object,
                )

            vault_safe = redact_registered_vault_values(value)
            try:
                decoded = decode(vault_safe)
            except ValueError:
                if vault_safe != value:
                    if vault_safe.lstrip()[:1] not in ("{", "[", '"'):
                        return "***"
                    # Raw masking can invalidate JSON (for example, by replacing
                    # an unquoted number). Scrub the decoded values instead.
                    try:
                        decoded = decode(value)
                    except ValueError:
                        return "***"
                    scrubbed = _redact_decoded_values(decoded, serialized_source=True, header_pairs=header_pairs)
                    rebuilt = _dump_history_body(scrubbed)
                    return rebuilt if redact_registered_vault_values(rebuilt) == rebuilt else "***"
            else:
                scrubbed = _redact_decoded_values(decoded, serialized_source=True, header_pairs=header_pairs)
                # Dropped duplicate fields have not been scrubbed, even when
                # the retained values match the parsed object.
                if has_duplicates or scrubbed != decoded:
                    return _dump_history_body(scrubbed)
                return vault_safe
        return redact_sensitive_text(value, force=True)
    if isinstance(value, (dict, list, tuple)) and not serialized_source:
        # Native arguments have no original JSON bytes to check. Test the common
        # JSON encodings for a whole vault document before visiting its members.
        for separators in (None, (",", ":")):
            encoded = json.dumps(value, ensure_ascii=False, separators=separators)
            masked = redact_registered_vault_values(encoded)
            if not masked.startswith(("{", "[")):
                return "***"
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = _redact_decoded_values(key, serialized_source=serialized_source)
            field = key.casefold() if isinstance(key, str) else ""
            if field in _CREDENTIAL_HEADERS or is_secret_field_name(key):
                result[safe_key] = _mask_credential_field(item)
            else:
                result[safe_key] = _redact_decoded_values(
                    item, serialized_source=serialized_source, header_pairs=field in ("headers", "request_headers"),
                )
        return result
    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            if header_pairs:
                if isinstance(item, dict) and isinstance(name := item.get("name"), str):
                    if name.casefold() in _CREDENTIAL_HEADERS and "value" in item:
                        item = {**item, "value": _mask_credential_field(item["value"])}
                elif (isinstance(item, (list, tuple)) and len(item) == 2
                        and isinstance(item[0], str) and item[0].casefold() in _CREDENTIAL_HEADERS):
                    item = [item[0], _mask_credential_field(item[1])]
            items.append(_redact_decoded_values(item, serialized_source=serialized_source))
        return items
    return value


def _render_tool_calls(tool_calls: Any, tool_names: dict[str, str]) -> list[str]:
    """Describe prior calls as history, not as executable tool-call syntax."""
    if not isinstance(tool_calls, (list, tuple)):
        return []
    rendered = []

    def historical_arguments(value: Any) -> str:
        try:
            value = _redact_decoded_values(value)
            encoded = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            return '"[unserializable historical value omitted]"'
        return _history_json(encoded)

    for call in tool_calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        call_id, name = str(call.get("id") or ""), str(function.get("name") or "")
        if call_id:
            tool_names[call_id] = name
        safe_id = json.dumps(redact_sensitive_text(call_id, force=True), ensure_ascii=False)
        safe_name = json.dumps(redact_sensitive_text(name, force=True), ensure_ascii=False)
        rendered.append(
            f"Historical tool call: id={_history_json(safe_id)}, name={_history_json(safe_name)}, "
            f"arguments={historical_arguments(function.get('arguments'))}"
        )
    return rendered


def _tool_result_origin(message: dict[str, Any], tool_names: dict[str, str]) -> str:
    call_id = str(message.get("tool_call_id") or "")
    name = tool_names.get(call_id) or str(message.get("name") or "")
    if not name and (normalized_id := call_id.split("|", 1)[0].strip()):
        matches = (
            value for key, value in tool_names.items()
            if key.split("|", 1)[0].strip() == normalized_id
        )
        first = next(matches, "")
        if next(matches, None) is None:
            name = first
    origin = {
        key: redact_sensitive_text(value, force=True)
        for key, value in (("tool_call_id", call_id), ("name", name)) if value
    }
    return f" {_history_json(origin)}" if origin else ""


def _render_content_part(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    part_type = part.get("type")
    if isinstance(part_type, str) and part_type in _MEDIA_PART_TYPES:
        return f"[{part_type} attachment omitted: the OMP ACP provider forwards text only]"
    if isinstance(part.get("text"), str):
        return part["text"].strip()
    return ""


def _render_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, dict):
        part_type = content.get("type")
        if isinstance(part_type, str) and part_type in _MEDIA_PART_TYPES:
            return _render_content_part(content)
        if "text" in content:
            return str(content.get("text") or "").strip()
        if isinstance(content.get("content"), str):
            return content["content"].strip()
        return json.dumps(content, ensure_ascii=True)
    if isinstance(content, list):
        return "\n".join(
            rendered for part in content
            if (rendered := _render_content_part(part)) or isinstance(part, str)
        ).strip()
    return str(content).strip()


def accepts_tool_calls(tools: Any, tool_choice: Any) -> bool:
    """Whether the caller offered tools; otherwise ``<tool_call>`` text is only text."""
    return bool(tools) and tool_choice != "none"


def build_completion(
    response_text: str, reasoning: str, model: str | None, *, stop_reason: str, allow_tool_calls: bool
) -> Any:
    if stop_reason == "cancelled":
        raise ACPCancelledError("OMP ACP prompt cancelled.")
    if stop_reason == "max_turn_requests":
        # Hermes automatically continues a `length` response in a new completion.
        # Exhausting the ACP turn budget must not restart already-executed work.
        raise ACPError(
            "OMP ACP stopped because max_turn_requests was reached.",
            phase="prompt",
            method="session/prompt",
            prompt_dispatched=True,
        )
    if stop_reason not in {"end_turn", "max_tokens", "refusal"}:
        raise ACPError(
            f"Unsupported OMP ACP stop reason: {stop_reason!r}.",
            phase="prompt",
            method="session/prompt",
            prompt_dispatched=True,
        )
    if stop_reason == "end_turn" and allow_tool_calls:
        tool_calls, cleaned_text = extract_tool_calls_from_text(response_text)
    else:
        tool_calls, cleaned_text = [], response_text
    refusal = None
    if stop_reason == "refusal":
        refusal = cleaned_text or "The ACP agent refused to continue."
        cleaned_text = refusal
    message = SimpleNamespace(
        content=cleaned_text,
        tool_calls=tool_calls,
        reasoning=reasoning or None,
        reasoning_content=reasoning or None,
        reasoning_details=None,
        refusal=refusal,
    )
    finish_reason = "length" if stop_reason == "max_tokens" else "tool_calls" if tool_calls else "stop"
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=SimpleNamespace(
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        ),
        model=model or "omp-acp",
        acp_stop_reason=stop_reason,
    )


def completion_to_stream_chunks(completion: Any) -> Any:
    chunks = _hermes_completion_to_stream_chunks(completion)
    for chunk in chunks:
        for choice in chunk.choices:
            choice.delta.refusal = completion.choices[0].message.refusal
            choice.delta.acp_stop_reason = completion.acp_stop_reason
    return chunks
