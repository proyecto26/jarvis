"""DurableHand knows the loaded context size and ends the task before a silent cut."""

import uuid

import pytest
from temporalio import activity
from temporalio.converter import DataConverter
from temporalio.worker import Worker

from tests.test_durablehand import (  # noqa: F401
    call,
    env,
    fake_assess,
    fake_shell,
    fake_stop,
    fake_verify,
)
from triforce.durablehand import activities
from triforce.durablehand.activities import LLMTurnRequest, LLMTurnResult, ModelInfo
from triforce.durablehand.core import Budget, SentPrompt, context_cut, most_tokens, next_prompt
from triforce.durablehand.workflow import DurableHandInput, DurableHandWorkflow
from triforce.llm.providers.lmstudio import LMStudioProvider

# -- provider -----------------------------------------------------------------

LISTING = {"data": [
    {"id": "org/model", "state": "not-loaded", "max_context_length": 131072},
    {"id": "mine", "state": "loaded", "loaded_context_length": 4096},
    {"id": "mine:2", "state": "loaded", "loaded_context_length": 8192},
    {"id": "odd", "state": "loaded"},
]}


def _serve(monkeypatch, body, status=200):
    import httpx

    seen = []

    def get(url, **kw):
        seen.append(url)
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    return seen


class TestLoadedContext:
    def test_reads_the_loaded_size_from_the_server_root(self, monkeypatch):
        seen = _serve(monkeypatch, LISTING)
        p = LMStudioProvider("http://host:1/v1/")
        assert p.loaded_context("mine") == 4096
        assert p.loaded_context("mine:2") == 8192
        assert seen[0] == "http://host:1/api/v0/models"

    @pytest.mark.parametrize("model", ["org/model", "absent", "odd", ""])
    def test_unknown_is_none(self, monkeypatch, model):
        # "org/model": loaded only under other identifiers, so no size is its own.
        _serve(monkeypatch, LISTING)
        assert LMStudioProvider("http://host:1/v1").loaded_context(model) is None

    @pytest.mark.parametrize("body,status", [({"error": "nope"}, 404), ({"error": "x"}, 200),
                                             ([1, 2], 200)])
    def test_other_servers_are_none(self, monkeypatch, body, status):
        _serve(monkeypatch, body, status)
        assert LMStudioProvider("http://host:1/v1").loaded_context("mine") is None

    def test_response_names_the_instance_that_served(self):
        r = LMStudioProvider().parse_response({"model": "mine:2", "choices": []}, "org/model")
        assert r.raw["served_model"] == "mine:2"


# -- activities ---------------------------------------------------------------


class FakeProvider:
    def __init__(self, error=None):
        self.error, self.asked = error, []

    def loaded_context(self, model_id):
        self.asked.append(model_id)
        return {"mine": 4096}.get(model_id)

    def generate(self, *a):
        from triforce.llm.providers.base import ProviderResponse

        if self.error:
            raise self.error
        return ProviderResponse(text="hi", raw={"served_model": "mine",
                                                "finish_reason": "stop"},
                                usage={"input": 5, "output": 1, "cached": 0})


def _use(monkeypatch, provider):
    from triforce.llm.providers import registry

    monkeypatch.setattr(registry, "get_provider", lambda name: provider)


async def test_turn_reports_the_size_of_the_serving_instance(monkeypatch):
    fake = FakeProvider()
    _use(monkeypatch, fake)
    turn = await activities.dh_llm_turn(LLMTurnRequest("lms-nemotron-3-nano-4b", []))
    assert turn.loaded_context == 4096 and fake.asked == ["mine"]
    assert turn.finish_reason == "stop" and not turn.overflow


async def test_prompt_the_server_cannot_cut_is_reported_not_raised(monkeypatch):
    import httpx

    body = {"error": 'predict returned 400: {"message":"request (5033 tokens) exceeds the '
                     'available context size (4096 tokens), try increasing it"}'}
    req = httpx.Request("POST", "http://host/v1/chat/completions")
    error = httpx.HTTPStatusError("400", request=req,
                                  response=httpx.Response(400, json=body, request=req))
    _use(monkeypatch, FakeProvider(error))
    turn = await activities.dh_llm_turn(LLMTurnRequest("lms-nemotron-3-nano-4b", []))
    assert turn.overflow and turn.loaded_context == 4096


async def test_payloads_without_the_new_fields_still_decode():
    conv = DataConverter.default.payload_converter
    old_info = {"model_id": "m", "provider": "lmstudio", "tags": [], "cost_per_1k": 0.0,
                "context_window": 8000, "supported": True, "sandbox_network": None}
    old_turn = {"text": "t", "tool_calls": [], "usage": {}, "provider": "lmstudio"}
    info, = conv.from_payloads(conv.to_payloads([old_info]), [ModelInfo])
    turn, = conv.from_payloads(conv.to_payloads([old_turn]), [LLMTurnResult])
    assert info.loaded_context is None
    assert (turn.loaded_context, turn.finish_reason, turn.overflow) == (None, "", False)


# -- estimate -----------------------------------------------------------------


def _msgs(*contents, system="sys"):
    return [{"role": "system", "content": system}] + [
        {"role": "user", "content": c} for c in contents]


class TestNextPrompt:
    def test_counts_only_what_is_new(self):
        sent = SentPrompt("sys", 1, 1000)
        base, added = next_prompt(sent, _msgs("x" * 9000, "new"), [])
        assert (base, added) == (1016, "new")

    def test_no_ratio_bounds_the_new_text(self):
        # A token is at least one byte, whatever the text is.
        assert most_tokens("abc " * 100) == 400
        assert most_tokens("\u00e9" * 10) == 20

    def test_a_note_changed_in_the_middle_is_only_that_change(self):
        sent = SentPrompt("head old tail", 0, 100)
        _, added = next_prompt(sent, _msgs(system="head new tail"), [])
        assert added == "new"

    def test_deleted_note_is_credited(self):
        sent = SentPrompt("base\n" + "note " * 790, 0, 3650)
        base, added = next_prompt(sent, _msgs("ok", system="base\n"), [])
        assert base == 3650 - 3950 // 8 + 16 and added == "ok"

    def test_cut_that_kept_a_dense_result(self):
        # Measured: 2022 tokens sent before, about 4400 now, 2895 read.
        sent = SentPrompt("sys", 0, 2022)
        assert context_cut(sent, _msgs("4821907 " * 300), [], 4096, 2895)
        assert not context_cut(sent, _msgs("4821907 " * 150), [], 4096, 3200)

    def test_a_fall_in_prompt_tokens_is_a_cut(self):
        sent = SentPrompt("sys", 1, 3375)
        msgs = _msgs("a", "word " * 1000)
        assert context_cut(sent, msgs, [], 4096, 1699)
        assert not context_cut(sent, msgs, [], 4096, 4050)

    def test_a_rise_far_below_what_was_added_is_a_cut(self):
        sent = SentPrompt("sys", 0, 600)
        msgs = _msgs("word " * 4000)
        assert context_cut(sent, msgs, [], 4096, 900)

    def test_a_fall_after_an_unseen_cut_is_a_cut(self):
        # The last count (3301) was itself cut; a few bytes more, far fewer read.
        sent = SentPrompt("sys", 1, 3301)
        assert context_cut(sent, _msgs("a", "exit 0"), [], 4096, 802)
        assert not context_cut(sent, _msgs("a", "exit 0"), [], 4096, 3310)

    def test_first_prompt(self):
        assert context_cut(SentPrompt(), _msgs("word " * 4000), [], 4096, 1700)
        assert not context_cut(SentPrompt(), _msgs("word " * 100), [], 4096, 130)

    def test_no_cut_is_claimed_when_everything_must_have_fitted(self):
        # Fewer bytes than the window holds tokens: nothing can have been dropped,
        # however few tokens the server reports.
        sent = SentPrompt("sys", 0, 1000)
        assert not context_cut(sent, _msgs("ab" * 1000), [], 8192, 1001)

    def test_deleted_notes_are_not_a_cut(self):
        sent = SentPrompt("base\n" + "note " * 600, 0, 3500)
        assert not context_cut(sent, _msgs("ok", system="base\n"), [], 4096, 2800)


# -- workflow -----------------------------------------------------------------

SCRIPT: list = []
COUNTS: list = []  # the server's answers to requests that only count tokens
PROBES: list = []
LOADED: list = [None]  # what dh_resolve_model reports
ASKED: list = []
COST: list = [0.0]


@activity.defn(name="dh_resolve_model")
async def resolve(model_id: str) -> ModelInfo:
    return ModelInfo(model_id, "lmstudio", ["tier:local"], COST[0], 128_000, True,
                     loaded_context=LOADED[0])


@activity.defn(name="dh_llm_turn")
async def llm(req: LLMTurnRequest) -> LLMTurnResult:
    if req.max_tokens == 1:
        PROBES.append(req.messages[0]["content"])
        return COUNTS.pop(0)
    ASKED.append(1)
    return SCRIPT.pop(0)


def turn(text="", calls=(), used=100, out=10, ctx=4096, **kw):
    return LLMTurnResult(text, list(calls), {"input": used, "output": out}, "lmstudio",
                         loaded_context=ctx, **kw)


def big(chars):
    return call("c", "shell", command="ls " + "ab " * (chars // 3))


def counted(tokens, ctx=4096, **kw):
    return turn(used=tokens, out=1, ctx=ctx, **kw)


async def run(env, *turns, loaded=4096, counts=(), budget=None):
    SCRIPT[:], LOADED[:], ASKED[:] = list(turns), [loaded], []
    COUNTS[:], PROBES[:] = list(counts), []
    COST[:] = [0.001 if budget else 0.0]
    q = f"dh-{uuid.uuid4()}"
    async with Worker(env.client, task_queue=q, workflows=[DurableHandWorkflow],
                      activities=[resolve, llm, fake_assess, fake_shell, fake_verify,
                                  fake_stop]):
        return await env.client.execute_workflow(
            DurableHandWorkflow.run, DurableHandInput(task="t", model_id="m",
                                                      budget=budget or Budget()),
            id=f"wf-{uuid.uuid4()}", task_queue=q)


@pytest.mark.parametrize("loaded", [4096, None])
async def test_status_line_shows_the_loaded_size(env, loaded):
    # None: the model is loaded by the first request, so the turn reports it.
    r = await run(env, turn("ok"), loaded=loaded)
    assert r.status == "done" and "context 110/4096 tokens" in r.meter_line


async def test_stops_before_a_prompt_that_cannot_fit(env):
    # 6000 chars at 2.46 per token: any chars-per-token guess lets this through.
    r = await run(env, turn(calls=[big(6000)], used=1870), turn("never"),
                  counts=[counted(2440)])
    assert r.status == "context_full" and len(ASKED) == 1
    assert "4096 tokens" in r.answer and "--context-length" in r.answer
    assert "ab ab" in PROBES[0]


async def test_a_prompt_that_fits_is_not_stopped(env):
    r = await run(env, turn(calls=[big(3000)], used=2000), turn("fine", used=2800),
                  counts=[counted(800)])
    assert (r.status, r.answer) == ("done", "fine") and len(PROBES) == 1
    assert "total in 5600 " in r.meter_line and r.turns == 2  # counted, not a turn


async def test_nothing_is_counted_far_from_the_limit(env):
    r = await run(env, turn(calls=[big(600)], used=900), turn("fine", used=1200))
    assert r.status == "done" and not PROBES


async def test_new_text_longer_than_the_window_ends_the_task(env):
    r = await run(env, turn(calls=[big(9000)], used=1000),
                  counts=[counted(0, overflow=True)])
    assert r.status == "context_full" and len(ASKED) == 1


async def test_oversized_first_prompt_is_not_sent(env):
    r = await run(env, loaded=256, counts=[counted(900, ctx=256)])
    assert r.status == "context_full" and not ASKED


async def test_deleting_a_note_frees_room(env):
    save = call("a", "memory", op="set", key="n", text="note " * 790)
    drop = call("b", "memory", op="delete", key="n")
    r = await run(env, turn(calls=[save], used=900), turn(calls=[drop], used=3600),
                  turn("fine", used=2900), counts=[counted(1500), counted(30)])
    assert (r.status, r.answer) == ("done", "fine")


async def test_a_cut_shows_even_when_the_size_lookup_fails(env):
    from tests.test_durablehand import RAN

    RAN.clear()
    r = await run(env, turn(calls=[big(600)], used=2900),
                  turn(calls=[call("x", "shell", command="ls after-cut")], used=1200,
                       ctx=None),
                  counts=[counted(300)])
    assert r.status == "context_full" and "4096 tokens" in r.answer
    assert not any("after-cut" in c for c in RAN)


async def test_cut_answer_is_not_acted_on(env):
    from tests.test_durablehand import RAN

    RAN.clear()
    r = await run(env, turn(calls=[big(600)], used=2900, out=10),
                  turn(calls=[call("x", "shell", command="ls after-cut")], used=1700),
                  counts=[counted(300)])
    assert r.status == "context_full" and "4096 tokens" in r.answer
    assert not any("after-cut" in c for c in RAN)


async def test_reply_stopped_by_the_window_is_not_done(env):
    r = await run(env, turn("half an ans", used=3600, out=496, finish_reason="length"))
    assert r.status == "context_full"


async def test_server_refusal_for_size_ends_the_same_way(env):
    r = await run(env, turn(used=0, out=0, overflow=True), loaded=None)
    assert r.status == "context_full" and "4096 tokens" in r.answer


async def test_unknown_size_behaves_as_before(env):
    r = await run(env, turn(calls=[big(9000)], used=3000, ctx=None),
                  turn("done anyway", used=1700, ctx=None), loaded=None)
    assert (r.status, r.answer) == ("done", "done anyway")
    assert "/128000 tokens" in r.meter_line


async def test_unverified_command_is_still_reported(env):
    r = await run(env, turn(calls=[call("a", "shell", command="ls crash")], used=4000))
    assert r.status == "unknown_outcome" and "Context full" in r.answer


async def test_a_count_without_usage_is_not_zero(env):
    silent = LLMTurnResult("", [], {}, "lmstudio", loaded_context=4096)
    r = await run(env, turn(calls=[big(6000)], used=2000), turn("never"), counts=[silent])
    assert r.status == "context_full" and len(ASKED) == 1


@pytest.mark.parametrize("seen", [4096, None])  # None: the size lookup failed
async def test_an_answer_from_a_smaller_instance_is_dropped(env, monkeypatch, seen):
    # Counted by the 8192 instance, answered by the 4096 one from a cut prompt that
    # is still too long to look cut.
    ran = []

    @activity.defn(name="dh_run_shell")
    async def shell(req):
        ran.append(req["command"][:5])
        return {"output": "ok", "exit_code": 0}

    monkeypatch.setitem(globals(), "fake_shell", shell)
    r = await run(env, turn(calls=[big(6000)], used=2022, ctx=8192),
                  turn(calls=[call("x", "shell", command="ls after")], used=3700, ctx=seen),
                  turn("never"), loaded=8192, counts=[counted(4400, ctx=8192)] * 2)
    assert r.status == "context_full"
    assert ("loaded with 4096" if seen else "part of it was dropped") in r.answer
    assert len(ASKED) == 2 and ran == ["ls ab"]


async def test_a_smaller_instance_that_fits_is_asked_again_only_if_needed(env):
    r = await run(env, turn("fine", used=100, ctx=4096), loaded=8192)
    assert r.status == "done" and len(ASKED) == 1


async def test_a_count_that_uses_up_the_budget_stops_the_task(env):
    r = await run(env, turn(calls=[big(3000)], used=2000), turn("never"),
                  counts=[counted(800)], budget=Budget(max_usd=0.0025))
    assert r.status == "budget" and len(ASKED) == 1
    assert "total in 2800 " in r.meter_line


async def test_stopping_after_a_count_reports_it(env):
    r = await run(env, turn(calls=[big(6000)], used=1870), counts=[counted(2440)])
    assert r.status == "context_full" and "total in 4310 " in r.meter_line


async def test_an_answer_of_unconfirmed_size_is_not_acted_on(env):
    from tests.test_durablehand import RAN

    # Dense text under the byte bound: nothing was counted and no cut shows.
    RAN.clear()
    r = await run(env, turn(calls=[big(2400)], used=1700, ctx=8192),
                  turn(calls=[call("x", "shell", command="ls after-cut")], used=3700,
                       ctx=None), turn("never", ctx=8192), loaded=8192)
    assert r.status == "error" and "loaded context size" in r.answer and not PROBES
    assert not any("after-cut" in c for c in RAN)


@pytest.mark.parametrize("known,size", [(True, 4096), (False, None)])
async def test_a_known_size_is_looked_up_again(monkeypatch, known, size):
    fake = FakeProvider()
    answers = [None, 4096]
    fake.loaded_context = lambda model: answers.pop(0)
    _use(monkeypatch, fake)
    turn = await activities.dh_llm_turn(
        LLMTurnRequest("lms-nemotron-3-nano-4b", [], size_known=known))
    assert turn.loaded_context == size


async def test_running_out_of_budget_still_reports_an_unverified_command(env):
    crash = [call("a", "shell", command="ls crash")]
    # The turn budget ends the task right after the command...
    r = await run(env, turn(calls=crash, used=100), turn("never"), budget=Budget(max_turns=1))
    assert r.status == "unknown_outcome" and "turn budget" in r.answer and len(ASKED) == 1
    # ...or the count of the new text uses up what was left.
    crash = [call("a", "shell", command="ls crash " + "ab " * 1000)]
    r = await run(env, turn(calls=crash, used=2000), turn("never"), counts=[counted(800)],
                  budget=Budget(max_usd=0.0025))
    assert r.status == "unknown_outcome" and len(ASKED) == 1 and len(PROBES) == 1
