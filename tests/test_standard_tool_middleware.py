from __future__ import annotations

import asyncio
import json
from pathlib import Path

from copilot_proxy_server.config import Settings
from copilot_proxy_server.models import AnthropicMessagesRequest, OpenAIChatRequest, OpenAIMessage
from copilot_proxy_server.middleware.adapters import (
    anthropic_tools_to_standard,
    openai_tools_to_standard,
    standard_tool_call_to_anthropic,
    standard_tool_call_to_openai,
)
from copilot_proxy_server.middleware.models import StandardFunctionCall, StandardToolCall
from copilot_proxy_server.middleware.pipeline import ToolMiddlewarePipeline
from copilot_proxy_server.substrate_client import SubstrateCopilotError


def test_openai_tools_round_trip_preserves_response_shape() -> None:
    tools = [{"type": "function", "function": {"name": "get_weather", "description": "Get weather", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}, "required": ["location"]}}}]
    standard = openai_tools_to_standard(tools)
    assert len(standard) == 1
    assert standard[0].function.name == "get_weather"

    call = StandardToolCall(id="call_123", function=StandardFunctionCall(name="get_weather", arguments={"location": "London"}))
    dumped = standard_tool_call_to_openai(call).model_dump()
    assert dumped["id"] == "call_123"
    assert dumped["type"] == "function"
    assert dumped["function"]["name"] == "get_weather"
    assert json.loads(dumped["function"]["arguments"]) == {"location": "London"}


def test_anthropic_tools_round_trip_preserves_tool_use_shape() -> None:
    tools = [{"name": "read_file", "description": "Read file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]
    standard = anthropic_tools_to_standard(tools)
    assert len(standard) == 1
    assert standard[0].function.name == "read_file"

    block = standard_tool_call_to_anthropic(StandardToolCall(id="toolu_123", function=StandardFunctionCall(name="read_file", arguments={"path": "a.txt"})))
    assert block == {"type": "tool_use", "id": "toolu_123", "name": "read_file", "input": {"path": "a.txt"}}


def test_openai_compatible_accepts_anthropic_shaped_tool_schema() -> None:
    standard = openai_tools_to_standard([{"name": "Read", "description": "Read file contents", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}}])
    assert len(standard) == 1
    assert standard[0].function.name == "Read"
    assert standard[0].function.parameters["properties"]["file_path"]["type"] == "string"


def test_minimum_openai_preflight_preserves_request_and_normalizes_tools() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    request = OpenAIChatRequest(model="m365-opus", messages=[OpenAIMessage(role="user", content="inspect files")], tools=[{"type": "function", "function": {"name": "Glob", "description": "Find files", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}}}, {"name": "Read", "description": "Read file contents", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}}])
    new_request, prompt, tools = pipeline.preflight_openai(request)
    assert new_request is request
    assert prompt is None
    assert [tool["function"]["name"] for tool in tools] == ["Glob", "Read"]
    assert request.tools is not None


def test_minimum_anthropic_preflight_translates_tools_to_openai_shape() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    request = AnthropicMessagesRequest(model="m365-opus", messages=[], tools=[{"name": "read_file", "description": "Read file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}])
    proxy_request, prompt, tools = pipeline.preflight_anthropic(request)
    assert prompt is None
    assert proxy_request.tools == tools
    assert proxy_request.tools[0]["type"] == "function"
    assert proxy_request.tools[0]["function"]["name"] == "read_file"


def test_pipeline_never_reports_active_internal_execution() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    openai_request = OpenAIChatRequest(model="m365-opus", messages=[OpenAIMessage(role="user", content="hi")], tools=[{"type": "function", "function": {"name": "test_tool"}}])
    anthropic_request = AnthropicMessagesRequest(model="m365-opus", messages=[], tools=[{"name": "test_tool", "input_schema": {"type": "object"}}])
    assert pipeline.is_openai_active(openai_request) is False
    assert pipeline.is_anthropic_active(anthropic_request) is False
    assert pipeline.force_non_streaming is False


def test_openai_to_anthropic_tool_translation() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    request = OpenAIChatRequest(model="m365-opus", messages=[OpenAIMessage(role="user", content="hi")], tools=[{"type": "function", "function": {"name": "search", "description": "Search things", "parameters": {"type": "object"}}}])
    assert pipeline.anthropic_tools_from_openai(request) == [{"name": "search", "description": "Search things", "input_schema": {"type": "object"}}]


def test_received_tool_call_block_becomes_openai_tool_calls() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text('EXT_TOOL: [{"id":"call_fixed","name":"Read","arguments":{"file_path":"README.md"}}] :END_EXT_TOOL')

    assert text == ""
    assert calls is not None
    assert len(calls) == 1
    dumped = calls[0].model_dump()
    assert dumped["id"] == "call_fixed"
    assert dumped["type"] == "function"
    assert dumped["function"]["name"] == "Read"
    assert json.loads(dumped["function"]["arguments"]) == {"file_path": "README.md"}


def test_surrounding_text_means_no_tool_calls() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text('EXT_TOOL: [{"id":"toolu_fixed","name":"Glob","arguments":{"pattern":"**/*"}}]\nI will inspect files.')

    assert calls is None
    assert text == 'EXT_TOOL: [{"id":"toolu_fixed","name":"Glob","arguments":{"pattern":"**/*"}}]\nI will inspect files.'


def test_surrounding_text_still_extracts_tool_calls() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'Let me check.\n'
        'EXT_TOOL: [{"id":"call_1","name":"Read","arguments":{"file_path":"a.txt"}}, {"id":"call_2","name":"Write","arguments":{"file_path":"b.txt","content":"hello"}}] :END_EXT_TOOL\n'
        'Done.'
    )

    assert text == ""
    assert calls is not None
    assert len(calls) == 2
    assert calls[0].id == "call_1"
    assert calls[0].function.name == "Read"
    assert calls[1].id == "call_2"
    assert calls[1].function.name == "Write"


def test_ext_tool_with_surrounding_text_passthrough() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'Let me check that.\n'
        'EXT_TOOL: [{"id":"call_1","name":"Glob","arguments":{"pattern":"**/*.py"}}]\n'
        'EXT_TOOL: [{"id":"call_2","name":"Read","arguments":{"file_path":"main.py"}}]\n'
        'Done.'
    )

    assert calls is None
    assert text == 'Let me check that.\nEXT_TOOL: [{"id":"call_1","name":"Glob","arguments":{"pattern":"**/*.py"}}]\nEXT_TOOL: [{"id":"call_2","name":"Read","arguments":{"file_path":"main.py"}}]\nDone.'


def test_multiple_tools_in_single_ext_tool_block() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"id":"call_1","name":"Read","arguments":{"file_path":"a.txt"}}, {"id":"call_2","name":"Write","arguments":{"file_path":"b.txt","content":"hello"}}] :END_EXT_TOOL'
    )

    assert text == ""
    assert calls is not None
    assert len(calls) == 2
    assert calls[0].id == "call_1"
    assert calls[0].function.name == "Read"
    assert calls[1].id == "call_2"
    assert calls[1].function.name == "Write"


def test_malformed_ext_tool_block_rejects_entire_response() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: not valid json\n'
        'EXT_TOOL: [{"id":"call_1","name":"Read","arguments":{"file_path":"a.txt"}}] :END_EXT_TOOL'
    )

    assert calls is None
    assert text.startswith("EXT_TOOL_FAILURE: JSON parse failed at character 0")
    assert "near 'not ...'" in text
    assert text.endswith("Fix the payload and resend the complete EXT_TOOL block.")


def test_malformed_ext_tool_returns_failure_without_recovery() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    malformed = 'EXT_TOOL: [{"name":"Bash","arguments":{"command":"run ("stop")"}}] :END_EXT_TOOL'

    calls, text = pipeline.tool_calls_from_text(malformed)

    assert calls is None
    assert text.startswith("EXT_TOOL_FAILURE: JSON parse failed at character ")
    assert "... (\"stop..." in text
    assert text.endswith("Fix the payload and resend the complete EXT_TOOL block.")


def test_invalid_tool_arguments_return_failure() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"name":"Read","arguments":"not-json"}] :END_EXT_TOOL'
    )

    assert calls is None
    assert text.startswith("EXT_TOOL_FAILURE: arguments for tool 'Read' failed JSON parsing")
    assert "near 'not-...'" in text
    assert text.endswith("Fix the payload and resend the complete EXT_TOOL block.")


def test_ext_tool_failure_is_retried_upstream_before_returning() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    malformed = 'EXT_TOOL: [{"name":"Read","arguments":"not-json"}] :END_EXT_TOOL'
    corrected = 'EXT_TOOL: [{"id":"call_fixed","name":"Read","arguments":{"file_path":"README.md"}}] :END_EXT_TOOL'

    class Client:
        def __init__(self) -> None:
            self.prompts = []

        async def chat(self, prompt, additional_context, session, tone, images):
            self.prompts.append(prompt)
            return corrected

    client = Client()
    calls, text = asyncio.run(
        pipeline.tool_calls_with_failure_retry(malformed, client)
    )

    assert text == ""
    assert len(client.prompts) == 1
    assert client.prompts[0].startswith("EXT_TOOL_FAILURE:")
    assert calls is not None
    assert calls[0].id == "call_fixed"


def test_special_list_uses_new_suffix_and_returns_schema() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"special_list":""}] :EXT_TOOL_END'
    )

    assert calls is None
    assert text.startswith("SPECIAL_TOOL_OUTPUT:")


def test_special_goal_and_tasks_mutate_session() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    session = type("Session", (), {"goal": "", "tasks": []})()
    items = [
        {"goal": "Ship middleware"},
        {"m_tasks": [["add", "write tests"], ["add", "write tests"], ["add", "document"], ["rm", "document"]]},
    ]

    output = pipeline._execute_special_items(items, session)

    assert session.goal == "Ship middleware"
    assert session.tasks == ["write tests"]
    assert "Goal: Ship middleware" in output
    assert "- write tests" in output


def test_special_tools_cannot_mix_with_normal_calls() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"goal":"x"},{"name":"Read","arguments":{}}] :EXT_TOOL_END'
    )

    assert calls is None
    assert text.startswith("EXT_TOOL_FAILURE:")


def test_repeated_malformed_tool_output_never_leaks_failure_to_client() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    malformed = 'EXT_TOOL: [{"name":"Read","arguments":"not-json"}] :END_EXT_TOOL'

    class Client:
        def __init__(self) -> None:
            self.prompts = []

        async def chat(self, prompt, additional_context, session, tone, images):
            self.prompts.append(prompt)
            return malformed

    client = Client()
    try:
        asyncio.run(pipeline.tool_calls_with_failure_retry(malformed, client))
    except SubstrateCopilotError as exc:
        assert "EXT_TOOL_FAILURE" not in str(exc)
        assert "valid middleware response" in str(exc)
    else:
        raise AssertionError("expected malformed correction exhaustion to raise")

    assert len(client.prompts) == 3
    assert all(prompt.startswith("EXT_TOOL_FAILURE:") for prompt in client.prompts)


def test_non_tool_call_text_passes_through() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text("plain answer")

    assert calls is None
    assert text == "plain answer"


def test_failed_ext_samples_are_rejected_without_recovery() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    samples = [
        'EXT_TOOL: [{"name":"Bash","arguments":{"command":"run ("stop")"}}] :END_EXT_TOOL',
        'EXT_TOOL: [{"name":"Edit","arguments":{"old_string":"call("bad")"}}] :END_EXT_TOOL',
    ]

    for sample in samples:
        calls, text = pipeline.tool_calls_from_text(sample)

        assert calls is None
        assert text.startswith("EXT_TOOL_FAILURE: JSON parse failed at character ")


def test_markers_do_not_require_surrounding_spaces() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'prefix EXT_TOOL:[{"id":"call_1","name":"Read","arguments":{}}]:END_EXT_TOOL suffix'
    )

    assert text == ""
    assert calls is not None
    assert len(calls) == 1
    assert calls[0].id == "call_1"


def test_trailing_quote_after_suffix() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"id":"call_1","name":"Read","arguments":{"file_path":"test.md"}}] :END_EXT_TOOL"'
    )

    assert calls is not None
    assert len(calls) == 1
    assert calls[0].id == "call_1"
    assert calls[0].function.name == "Read"
    assert text == ""


def test_cmpr_line_after_suffix() -> None:
    pipeline = ToolMiddlewarePipeline(Settings(access_token="fake"))
    calls, text = pipeline.tool_calls_from_text(
        'EXT_TOOL: [{"id":"call_1","name":"Read","arguments":{"file_path":"test.md"}}] :END_EXT_TOOL\n-cmpr'
    )

    assert calls is not None
    assert len(calls) == 1
    assert calls[0].id == "call_1"
    assert calls[0].function.name == "Read"
    assert text == ""
