"""agent-desktop adapter (mocked subprocess) and LM Studio provider (no network)."""

import json
import subprocess

import pytest

from triforce.desktop import (
    AgentDesktop,
    DesktopError,
    build_action_argv,
    delivered_verified,
    is_retryable,
    project_candidates,
)
from triforce.llm.providers.lmstudio import LMStudioProvider

REF = "@s1abc:e3"
SNAP = {
    "tree": {
        "role": "window", "name": "Notepad",
        "children": [
            {"ref": REF, "role": "button", "name": "Save", "states": ["enabled"],
             "available_actions": ["click"], "value": "SECRET"},
            {"role": "group", "children": [
                {"ref": "@s1abc:e4", "role": "edit", "name": "Body", "value": "SECRET"},
                {"ref": "@e9", "role": "button", "name": "bare ref is invalid"},
            ]},
        ],
    }
}


class TestCandidates:
    def test_projection_keeps_refs_and_drops_values(self):
        c = project_candidates(SNAP)
        assert [x.ref for x in c] == [REF, "@s1abc:e4"]
        assert "SECRET" not in " ".join(x.render() for x in c)
        assert c[0].actions == ("click",)

    def test_limit(self):
        assert len(project_candidates(SNAP, limit=1)) == 1


class TestArgv:
    def test_click(self):
        assert build_action_argv("click", REF, [REF]) == ["click", "--", REF]

    def test_text_after_double_dash(self):
        argv = build_action_argv("set-value", REF, [REF], "--headed")
        assert argv == ["set-value", "--", REF, "--headed"]

    @pytest.mark.parametrize("action,ref,allowed,text", [
        ("launch", REF, [REF], None),           # not allowlisted
        ("click", "@e3", ["@e3"], None),        # bare ref
        ("click", "@s1abc:e5", [REF], None),    # not offered this turn
        ("click", REF, [REF], "x"),             # click takes no text
        ("set-value", REF, [REF], None),        # needs text
    ])
    def test_rejections(self, action, ref, allowed, text):
        with pytest.raises(ValueError):
            build_action_argv(action, ref, allowed, text)


class TestEnvelope:
    def test_retry_only_when_not_delivered(self):
        assert is_retryable({"ok": False, "error": {"disposition": {"delivery": "not_delivered"}}})
        assert not is_retryable({"ok": False, "error": {"disposition": {"delivery": "unknown"}}})

    def test_delivered_verified(self):
        assert delivered_verified({"ok": True, "data": {"disposition":
                                                        {"delivery": "delivered_verified"}}})

    def test_call_parses_envelope_and_never_uses_shell(self):
        seen = {}

        def runner(argv, timeout):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "data": {}}), "")

        env = AgentDesktop(exe="ad.exe", runner=runner).act("click", REF, [REF])
        assert env["ok"] and seen["argv"] == ["ad.exe", "click", "--", REF]

    def test_bad_output(self):
        def runner(argv, timeout):
            return subprocess.CompletedProcess(argv, 1, "garbage", "boom")

        with pytest.raises(DesktopError) as e:
            AgentDesktop(exe="ad.exe", runner=runner).call("status")
        assert e.value.code == "BAD_OUTPUT"

    def test_not_installed(self):
        d = AgentDesktop(exe="", runner=lambda a, t: None)
        d._exe = None
        with pytest.raises(DesktopError):
            d.call("status")

    def test_snapshot_root_validated(self):
        d = AgentDesktop(exe="ad.exe", runner=lambda a, t: None)
        with pytest.raises(ValueError):
            d.snapshot("w-1", root="--headed")


class TestLMStudio:
    def test_body_with_schema_and_bare_tools(self):
        p = LMStudioProvider(base_url="http://x/v1")
        body = p.build_body("m", [{"role": "user", "content": "hi"}],
                            tools=[{"name": "shell", "parameters": {"type": "object"}}],
                            params={"response_schema": {"type": "object"}, "max_tokens": 5})
        assert body["tools"][0]["function"]["name"] == "shell"
        assert body["response_format"]["type"] == "json_schema"
        assert body["max_tokens"] == 5

    def test_parse_tool_calls_and_usage(self):
        data = {
            "choices": [{"finish_reason": "tool_calls", "message": {
                "content": None,
                "tool_calls": [{"id": "c1", "function": {"name": "shell",
                                                         "arguments": "{\"command\": \"ls\"}"}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                      "prompt_tokens_details": {"cached_tokens": 4}},
        }
        r = LMStudioProvider(base_url="http://x/v1").parse_response(data, "m")
        assert r.function_calls[0] == {"id": "c1", "name": "shell", "args": {"command": "ls"}}
        assert r.usage == {"input": 10, "output": 3, "cached": 4} and r.text == ""

    def test_bad_arguments_preserved(self):
        data = {"choices": [{"message": {"tool_calls": [
            {"id": "c", "function": {"name": "x", "arguments": "{oops"}}]}}]}
        r = LMStudioProvider(base_url="http://x/v1").parse_response(data, "m")
        assert r.function_calls[0]["args"] == {"_raw": "{oops"}
