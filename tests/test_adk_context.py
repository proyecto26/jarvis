"""An ADK agent on LM Studio never uses an answer built on a cut conversation."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.integration import importorskip

importorskip("litellm")
importorskip("google.adk")

from google.adk.agents import Agent  # noqa: E402
from google.adk.agents.run_config import RunConfig, StreamingMode  # noqa: E402
from google.adk.models.lite_llm import LiteLLMClient  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from triforce.llm.adk import adk_model  # noqa: E402
from triforce.llm.adk_lmstudio import ContextCheckedClient, ContextFullError  # noqa: E402
from triforce.llm.providers.lmstudio import LMStudioProvider  # noqa: E402
from triforce.llm.registry import get_registry  # noqa: E402

MODEL = "openai/gpt-oss-20b"


class FakeLMStudio:
    """Streams scripted answers: (text or tool name, prompt tokens, finish reason)."""

    def __init__(self, window=4096):
        self.window, self.script, self.chats, self.probes = window, [], [], []
        self.count = 1000  # what a one-token request reports
        self.lookups = 0


@pytest.fixture
def lm(monkeypatch):
    fake = FakeLMStudio()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body, kind="application/json"):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            fake.lookups += 1
            if fake.window is None:
                return self._send(404, "{}")
            self._send(200, json.dumps({"data": [
                {"id": MODEL, "state": "loaded", "loaded_context_length": fake.window}]}))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body.get("max_tokens") == 1:
                fake.probes.append(body["messages"][0]["content"])
                return self._send(200, json.dumps({"model": MODEL, "choices": [], "usage": {
                    "prompt_tokens": fake.count, "completion_tokens": 1}}))
            fake.chats.append(body["messages"])
            answer, used, finish = fake.script.pop(0)
            if finish == "refused":
                return self._send(400, json.dumps({"error": f"request ({used} tokens) exceeds "
                                                   f"the available context size ({fake.window} "
                                                   "tokens), try increasing it"}))
            delta = {"role": "assistant", "content": answer}
            if answer == "read_gauge":
                finish = "tool_calls"
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"c{len(fake.chats)}", "type": "function",
                    "function": {"name": "read_gauge", "arguments": '{"name": "oil"}'}}]}
            head = {"id": "r", "object": "chat.completion.chunk", "created": 0, "model": MODEL}
            parts = [{**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                     {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                     {**head, "choices": [], "usage": {"prompt_tokens": used,
                                                       "completion_tokens": 10,
                                                       "total_tokens": used + 10}}]
            self._send(200, "".join(f"data: {json.dumps(p)}\n\n" for p in parts)
                       + "data: [DONE]\n\n", "text/event-stream")

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("LMSTUDIO_BASE_URL", f"http://127.0.0.1:{httpd.server_port}/v1")
    yield fake
    httpd.shutdown()
    httpd.server_close()


class Chat:
    """One ADK session of an agent with a tool, streaming like the chat server."""

    def __init__(self):
        self.ran = []

        def read_gauge(name: str) -> dict:
            """Read a gauge."""
            self.ran.append(name)
            return {"value": 42}

        agent = Agent(name="executor", instruction="Help.", tools=[read_gauge],
                      model=adk_model(get_registry().get("lms-gpt-oss-20b")))
        self.runner, self.session = InMemoryRunner(agent=agent, app_name="t"), None

    async def say(self, text):
        service = self.runner.session_service
        self.session = self.session or await service.create_session(app_name="t", user_id="u")
        out = ""
        async for event in self.runner.run_async(
                user_id="u", session_id=self.session.id,
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            if event.partial:
                out += "".join(p.text or "" for p in event.content.parts)
        return out


async def test_a_short_chat_answers_and_asks_for_nothing_extra(lm):
    lm.script = [("read_gauge", 200, ""), ("42", 260, "stop"), ("still 42", 300, "stop")]
    chat = Chat()
    assert await chat.say("oil?") == "42"
    assert await chat.say("and now?") == "still 42"
    assert chat.ran == ["oil"] and lm.probes == [] and lm.lookups == 3


async def test_a_lower_count_than_before_ends_the_turn(lm):
    lm.script = [("hello", 1500, "stop"), ("I read all of it", 700, "stop")]
    chat = Chat()
    await chat.say("hi")
    with pytest.raises(ContextFullError, match="read only 700 tokens.*new chat"):
        await chat.say("and now?")


async def test_tool_calls_of_a_cut_answer_do_not_run(lm):
    lm.script = [("hello", 1500, "stop"), ("read_gauge", 700, "")]
    chat = Chat()
    await chat.say("hi")
    with pytest.raises(ContextFullError):
        await chat.say("read the oil gauge")
    assert chat.ran == [] and len(lm.chats) == 2


async def test_a_prompt_that_cannot_fit_is_not_sent(lm):
    lm.script, lm.count = [("hello", 1500, "stop")], 3000
    chat = Chat()
    await chat.say("hi")
    with pytest.raises(ContextFullError, match="loaded with 4096 tokens.*no room"):
        await chat.say("x" * 9000)
    assert len(lm.chats) == 1 and len(lm.probes) == 1 and "x" * 9000 in lm.probes[0]


async def test_new_text_is_counted_by_the_server_near_the_limit(lm):
    lm.script, lm.count = [("hello", 1500, "stop"), ("ok", 2510, "stop")], 1000
    chat = Chat()
    await chat.say("hi")
    assert await chat.say("x" * 9000) == "ok" and len(lm.probes) == 1


async def test_a_refused_first_message_says_so(lm):
    lm.script = [("", 9000, "refused")]
    with pytest.raises(ContextFullError, match="loaded with 4096 tokens.*refused"):
        await Chat().say("x" * 40000)


async def test_a_reply_stopped_by_the_window_is_not_used(lm):
    lm.script = [("hello", 1500, "stop"), ("half a rep", 4086, "length")]
    lm.count = 1500
    chat = Chat()
    await chat.say("hi")
    with pytest.raises(ContextFullError, match="filled up"):
        await chat.say("x" * 9000)


async def test_a_model_reloaded_smaller_is_noticed(lm):
    lm.window = 32768
    lm.script = [("hello", 5000, "stop"), ("hm", 5020, "stop")]
    chat = Chat()
    await chat.say("hi")
    lm.window = 4096
    with pytest.raises(ContextFullError, match="smaller loaded copy"):
        await chat.say("and now?")


async def test_a_chat_that_fits_a_smaller_reload_goes_on(lm):
    lm.window = 32768
    lm.script, lm.count = [("hello", 2000, "stop"), ("fine", 3000, "stop")], 1000
    chat = Chat()
    await chat.say("hi")
    lm.window = 4096
    assert await chat.say("some words " * 460) == "fine" and len(lm.probes) == 1


async def test_without_a_size_a_cut_still_shows(lm):
    lm.window = None
    lm.script = [("hello", 1500, "stop"), ("fine", 1530, "stop"), ("cut", 60, "stop")]
    chat = Chat()
    await chat.say("hi")
    assert await chat.say("and now?") == "fine"
    assert lm.probes == [] and lm.lookups == 1  # it is not asked again for a while
    with pytest.raises(ContextFullError):
        await chat.say("and now?")


# -- the client alone ----------------------------------------------------------------


class Usage:
    completion_tokens = 5

    def __init__(self, used):
        self.prompt_tokens = used


class Answer:
    model, choices = MODEL, []

    def __init__(self, used):
        self.usage = Usage(used)


@pytest.fixture
def client(monkeypatch):
    counts = []

    async def answer(self, model, messages, tools, **kwargs):
        return Answer(counts.pop(0))

    monkeypatch.setattr(LiteLLMClient, "acompletion", answer)
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: 8192)
    c = ContextCheckedClient(LMStudioProvider(), MODEL)
    c.counts = counts
    return c


SYSTEM = {"role": "system", "content": "Help."}
THOUGHT = "I should check the gauge first. " * 60  # about 420 tokens


def _loop(reasoning):
    call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}
    if reasoning:
        call["reasoning_content"] = THOUGHT
    return [SYSTEM, {"role": "user", "content": "oil?"}, call,
            {"role": "tool", "tool_call_id": "c1", "content": "42"}]


@pytest.mark.parametrize("reasoning,cut", [(True, False), (False, True)])
async def test_a_template_may_leave_out_earlier_reasoning(client, reasoning, cut):
    # Measured: Nemotron drops it once the user writes again (908 tokens, then 326).
    client.counts[:] = [908, 326]
    first = _loop(reasoning)
    await client.acompletion("m", first, None)
    follow = [*first, {"role": "assistant", "content": "42."}, {"role": "user", "content": "now?"}]
    if cut:
        with pytest.raises(ContextFullError):
            await client.acompletion("m", follow, None)
    else:
        await client.acompletion("m", follow, None)


@pytest.mark.parametrize("size", [8192, None])
async def test_reasoning_that_was_already_left_out_does_not_hide_a_cut(client, monkeypatch, size):
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: size)
    client.counts[:] = [1500, 1000, 1100, 500]
    chat = _loop(True)
    await client.acompletion("m", chat, None)
    for text in ("now?", "and now?"):  # from here on the template leaves it out
        chat = [*chat, {"role": "assistant", "content": "42."}, {"role": "user", "content": text}]
        await client.acompletion("m", chat, None)
    chat = [*chat, {"role": "assistant", "content": "42."}, {"role": "user", "content": "bye"}]
    with pytest.raises(ContextFullError):
        await client.acompletion("m", chat, None)


async def test_a_cut_inside_a_tool_loop_shows_despite_its_reasoning(client):
    client.counts[:] = [1500, 700]
    chat = _loop(True)
    await client.acompletion("m", chat, None)
    with pytest.raises(ContextFullError):  # no new user message: nothing is left out
        await client.acompletion("m", [*chat, *_loop(True)[2:]], None)


async def test_chats_that_share_the_client_do_not_mix(client):
    client.counts[:] = [3000, 100, 120]
    await client.acompletion("m", _loop(False), None)
    other = [SYSTEM, {"role": "user", "content": "hi"}]
    await client.acompletion("m", other, None)
    await client.acompletion("m", [*other, {"role": "assistant", "content": "hello"},
                                   {"role": "user", "content": "bye"}], None)


async def test_chats_that_start_with_the_same_words_keep_their_own_count(client, monkeypatch):
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: None)
    client.counts[:] = [3500, 200, 2048]
    hi = {"role": "user", "content": "hi"}
    guided = {"role": "system", "content": "Help.\n" + "Follow the guide. " * 610}
    await client.acompletion("m", [guided, hi], None)
    await client.acompletion("m", [SYSTEM, hi], None)
    with pytest.raises(ContextFullError):  # below the 3500 of its own last prompt
        await client.acompletion("m", [guided, hi, {"role": "assistant", "content": "hello"},
                                       {"role": "user", "content": "row " * 700}], None)


async def test_a_chat_that_went_further_does_not_replace_the_right_count(client, monkeypatch):
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: None)
    client.counts[:] = [3900, 200, 700, 2048]
    hi = {"role": "user", "content": "hi"}
    guided = {"role": "system", "content": "Help.\n" + "Follow the guide. " * 610}
    more = [{"role": "assistant", "content": "hello"}, {"role": "user", "content": "row " * 500}]
    await client.acompletion("m", [guided, hi], None)
    await client.acompletion("m", [SYSTEM, hi], None)
    await client.acompletion("m", [SYSTEM, hi, *more], None)
    with pytest.raises(ContextFullError):  # below the 3900 of its own last prompt
        await client.acompletion("m", [guided, hi, *more], None)


async def test_reasoning_is_worth_no_more_than_the_prompt_grew(client, monkeypatch):
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: None)
    client.counts[:] = [3000, 3500, 2048]
    chat = _loop(True)  # its reasoning is 1920 bytes, but only some 420 tokens
    await client.acompletion("m", chat[:2], None)
    await client.acompletion("m", chat, None)
    with pytest.raises(ContextFullError):  # below the 3000 without any reasoning
        await client.acompletion("m", [*chat, {"role": "assistant", "content": "42."},
                                       {"role": "user", "content": "row " * 700}], None)


async def test_other_chats_do_not_push_out_half_of_a_turn(client, monkeypatch):
    monkeypatch.setattr(LMStudioProvider, "loaded_context", lambda self, model_id: None)
    monkeypatch.setattr("triforce.llm.adk_lmstudio._REMEMBERED", 3)
    client.counts[:] = [3000, 3500, 100, 100, 2048]
    chat = _loop(True)
    await client.acompletion("m", chat[:2], None)
    await client.acompletion("m", chat, None)
    for text in ("a", "b"):
        await client.acompletion("m", [SYSTEM, {"role": "user", "content": text}], None)
    with pytest.raises(ContextFullError):
        await client.acompletion("m", [*chat, {"role": "assistant", "content": "42."},
                                       {"role": "user", "content": "row " * 700}], None)


async def test_state_in_the_system_message_may_shrink(client):
    client.counts[:] = [1000, 320]
    state = {"role": "system", "content": "Help.\nNotes: " + "gauge ok, " * 300 + "\nEnd."}
    turn = [{"role": "user", "content": "hi"}]
    await client.acompletion("m", [state, *turn], None)
    later = [*turn, {"role": "assistant", "content": "hello"}, {"role": "user", "content": "bye"}]
    await client.acompletion("m", [{"role": "system", "content": "Help.\nNotes: \nEnd."}, *later],
                             None)


def test_gemini_models_are_untouched():
    assert adk_model(get_registry().get("gemini-3.5-flash")) == "gemini-3.5-flash"
