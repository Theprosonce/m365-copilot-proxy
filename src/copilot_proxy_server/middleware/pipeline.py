from __future__ import annotations

import json
import uuid
from typing import Any

from copilot_proxy_server.models import AnthropicMessagesRequest, OpenAIChatRequest, ToolCall
from copilot_proxy_server.substrate_client import SubstrateCopilotError
from .adapters import (
    anthropic_tools_to_standard,
    openai_functions_to_standard,
    openai_tools_to_standard,
    standard_tool_call_to_openai,
    standard_tools_to_anthropic,
    standard_tools_to_openai,
)
from .models import StandardFunctionCall, StandardToolCall

_TOOL_CALL_PREFIX = "EXT_TOOL:"
_TOOL_CALL_SUFFIXES = (":EXT_TOOL_END", ":END_EXT_TOOL")

_SPECIAL_LIST = """Special middleware tools:
- {"special_list":""}
  Lists these schemas.
- {"goal":"sentence"}
  Replaces the current goal. Use an empty sentence to clear it.
- {"m_tasks":[["add","task1"],["rm","task2"]]}
  Adds or removes ordered tasks. Adding an existing task is idempotent; removal is exact.

Format:
EXT_TOOL: [{"special_list":""}] :EXT_TOOL_END"""


class ToolMiddlewarePipeline:
    """Minimum protocol-neutral tool translator.

    This build does not modify prompts or execute tools internally. It only
    translates client tool definitions and converts received EXT_TOOL blocks
    into real OpenAI/Anthropic-compatible message shapes.
    """

    def __init__(self, _settings: object | None = None):
        pass


    @property
    def force_non_streaming(self) -> bool:
        return False

    def is_openai_active(self, request: OpenAIChatRequest) -> bool:
        return False

    def preflight_openai(
        self, request: OpenAIChatRequest
    ) -> tuple[OpenAIChatRequest, str | None, list[dict[str, Any]]]:
        normalized_tools = self._normalize_openai_tools(request)
        return request, None, normalized_tools

    def openai_proxy_request_from_anthropic(
        self, request: AnthropicMessagesRequest
    ) -> OpenAIChatRequest:
        standard_tools = anthropic_tools_to_standard(request.tools)
        return OpenAIChatRequest(
            model=request.model,
            messages=[],
            tools=standard_tools_to_openai(standard_tools) or None,
            tool_choice=request.tool_choice,
        )

    def anthropic_tools_from_openai(
        self, request: OpenAIChatRequest
    ) -> list[dict[str, Any]]:
        standard_tools = [
            *openai_tools_to_standard(request.tools),
            *openai_functions_to_standard(request.functions),
        ]
        return standard_tools_to_anthropic(standard_tools)

    def is_anthropic_active(self, request: AnthropicMessagesRequest) -> bool:
        return False

    def preflight_anthropic(
        self, request: AnthropicMessagesRequest
    ) -> tuple[OpenAIChatRequest, str | None, list[dict[str, Any]]]:
        proxy_request = self.openai_proxy_request_from_anthropic(request)
        normalized_tools = self._normalize_openai_tools(proxy_request)
        return proxy_request, None, normalized_tools

    def _normalize_openai_tools(self, request: OpenAIChatRequest) -> list[dict[str, Any]]:
        return standard_tools_to_openai(
            [
                *openai_tools_to_standard(request.tools),
                *openai_functions_to_standard(request.functions),
            ]
        )

    def tool_calls_from_text(self, text: str) -> tuple[list[ToolCall] | None, str]:
        """Convert received EXT_TOOL blocks into OpenAI-compatible tool calls.

        Finds the first `EXT_TOOL:` marker and the last `:END_EXT_TOOL`
        marker, then parses the JSON between them.
        """
        start = text.find(_TOOL_CALL_PREFIX)
        if start == -1:
            return None, text

        suffix_positions = [
            (text.rfind(suffix), suffix)
            for suffix in _TOOL_CALL_SUFFIXES
            if text.rfind(suffix) != -1
        ]
        if not suffix_positions:
            return None, text
        end, _suffix = max(suffix_positions, key=lambda item: item[0])

        inner = text[start + len(_TOOL_CALL_PREFIX):end].strip()
        try:
            items = self._loads_tool_calls(inner)
            if any(self._is_special_item(item) for item in items):
                if not all(self._is_special_item(item) for item in items):
                    raise ValueError("special middleware tools cannot be mixed with normal tool calls")
                return None, "SPECIAL_TOOL_OUTPUT: pending session execution"
            calls = [self._tool_call_from_item(item) for item in items]
        except ValueError as exc:
            return None, f"EXT_TOOL_FAILURE: {exc}. Fix the payload and resend the complete EXT_TOOL block."

        return calls, ""

    async def tool_calls_with_failure_retry(
        self,
        text: str,
        client: Any,
        session: Any = None,
        tone: str = "Magic",
        images: Any = None,
    ) -> tuple[list[ToolCall] | None, str]:
        for _attempt in range(3):
            calls, parsed = self.tool_calls_from_text(text)
            if calls:
                return calls, parsed
            if parsed.startswith("EXT_TOOL_FAILURE:"):
                text = await client.chat(parsed, [], session, tone, images)
                continue
            if parsed.startswith("SPECIAL_TOOL_OUTPUT:"):
                payload_start = text.find(_TOOL_CALL_PREFIX) + len(_TOOL_CALL_PREFIX)
                suffix_positions = [
                    text.rfind(suffix) for suffix in _TOOL_CALL_SUFFIXES
                    if text.rfind(suffix) != -1
                ]
                items = self._loads_tool_calls(text[payload_start:max(suffix_positions)].strip())
                result = self._execute_special_items(items, session)
                text = await client.chat(result, [], session, tone, images)
                continue
            return None, parsed
        raise SubstrateCopilotError(
            "Substrate could not produce a valid middleware response after correction attempts."
        )

    def anthropic_content_from_tool_calls(
        self, calls: list[ToolCall] | None, text: str
    ) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = []
        if text and text.strip():
            content.append({"type": "text", "text": text})
        for call in calls or []:
            content.append(
                {
                    "type": "tool_use",
                    "id": call.id,
                    "name": call.function.name,
                    "input": self._args_obj(call.function.arguments),
                }
            )
        return content

    def _is_special_item(self, item: dict[str, Any]) -> bool:
        return len(item) == 1 and next(iter(item), None) in {"special_list", "goal", "m_tasks"}

    def _state_text(self, session: Any) -> str:
        goal = getattr(session, "goal", "") if session is not None else ""
        tasks = list(getattr(session, "tasks", [])) if session is not None else []
        lines = [f"Goal: {goal or '(not set)'}", "Tasks:"]
        lines.extend(f"- {task}" for task in tasks)
        if not tasks:
            lines.append("- (none)")
        return "\n".join(lines)

    def _execute_special_items(self, items: list[dict[str, Any]], session: Any) -> str:
        outputs: list[str] = []
        for item in items:
            if "special_list" in item:
                outputs.append(_SPECIAL_LIST)
                continue
            if session is None:
                return "SPECIAL_TOOL_OUTPUT: pending session execution"
            if "goal" in item:
                value = item["goal"]
                if not isinstance(value, str):
                    raise ValueError("goal must be a string")
                session.goal = value.strip()
                outputs.append("Goal updated.")
                continue
            operations = item["m_tasks"]
            if not isinstance(operations, list):
                raise ValueError("m_tasks must be an array of [operation, task] pairs")
            for operation in operations:
                if not isinstance(operation, list) or len(operation) != 2:
                    raise ValueError("each m_tasks entry must be [operation, task]")
                action, task = operation
                if action not in {"add", "rm"} or not isinstance(task, str) or not task.strip():
                    raise ValueError("task operations require add/rm and a non-empty task string")
                task = task.strip()
                if action == "add" and task not in session.tasks:
                    session.tasks.append(task)
                elif action == "rm" and task in session.tasks:
                    session.tasks.remove(task)
            outputs.append("Tasks updated.")
        return "EXT_TOOL_OUTPUT:\n" + self._state_text(session) + "\n\n" + "\n".join(outputs)

    def state_prefix(self, session: Any) -> str:
        if session is None or not (getattr(session, "goal", "") or getattr(session, "tasks", [])):
            return ""
        return self._state_text(session)

    def _loads_tool_calls(self, payload: str) -> list[dict[str, Any]]:
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            start = max(0, exc.pos - 3)
            end = min(len(payload), exc.pos + 4)
            excerpt = payload[start:end].replace("\n", "\\n")
            if start > 0:
                excerpt = f"...{excerpt}"
            if end < len(payload):
                excerpt = f"{excerpt}..."
            raise ValueError(
                f"JSON parse failed at character {exc.pos} near {excerpt!r}: {exc.msg}"
            ) from exc
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise ValueError("tool payload must be a JSON array or object")
        if not data:
            raise ValueError("tool payload contains no calls")
        for index, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError(f"tool call at index {index} must be a JSON object")
        return data

    def _tool_call_from_item(self, item: dict[str, Any]) -> ToolCall:
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool call name must be a non-empty string")
        arguments = item.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError as exc:
                start = max(0, exc.pos - 3)
                end = min(len(arguments), exc.pos + 4)
                excerpt = arguments[start:end].replace("\n", "\\n")
                if start > 0:
                    excerpt = f"...{excerpt}"
                if end < len(arguments):
                    excerpt = f"{excerpt}..."
                raise ValueError(
                    f"arguments for tool {name!r} failed JSON parsing at character {exc.pos} near {excerpt!r}: {exc.msg}"
                ) from exc
        if not isinstance(arguments, dict):
            raise ValueError(f"arguments for tool {name!r} must be a JSON object")
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f"call_{uuid.uuid4().hex[:24]}"
        return standard_tool_call_to_openai(
            StandardToolCall(
                id=call_id,
                function=StandardFunctionCall(name=name, arguments=arguments),
            )
        )

    def _args_obj(self, arguments: str) -> dict[str, Any]:
        try:
            obj = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return {}
        return obj if isinstance(obj, dict) else {}
