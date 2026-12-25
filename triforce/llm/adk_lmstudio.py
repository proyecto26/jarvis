"""The LM Studio client for ADK agents: a conversation that was cut is never used.

LM Studio answers 200 to a conversation longer than the loaded context and drops
its middle. Every call of an ADK agent passes through this client, which stops a
call that would not fit and refuses an answer whose prompt count shows a cut. ADK
runs tool calls only after the whole answer arrived, so none of them runs.

The arithmetic is the one DurableHand uses (``triforce.durablehand.core``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

from google.adk.models.lite_llm import LiteLLMClient

from triforce.durablehand.core import (
    SentPrompt,
    context_cut,
    most_tokens,
    next_prompt,
    reply_room,
)
from triforce.llm.providers.lmstudio import LMStudioProvider, refused_size

logger = logging.getLogger(__name__)

#: Conversations whose last prompt size is remembered, over all chats of the agent.
_REMEMBERED = 256
_RETRY_SIZE_S = 60.0


class ContextFullError(RuntimeError):
    """The conversation does not fit in the context the model is loaded with."""


@dataclass
class _Call:
    messages: list[dict]  # plain text, the system message first
    reasoning: list[int]  # bytes of earlier reasoning in each message
    tools: list
    key: str
    earlier: list[SentPrompt]  # the prompts this one may continue
    sent: SentPrompt  # the one it does continue
    window: Optional[int] = None
    base: int = 0  # tokens of the next prompt besides its new text
    added: str = ""  # that new text
    counted: int = 0  # its tokens, once the server counted them

    @property
    def need(self) -> int:
        return self.base + (self.counted or most_tokens(self.added))


class ContextCheckedClient(LiteLLMClient):
    def __init__(self, provider: LMStudioProvider, model_id: str) -> None:
        super().__init__()
        self._provider = provider
        self._model_id = model_id
        self._served = model_id  # the loaded instance that answered last
        self._window: Optional[int] = None  # the size confirmed after the last answer
        self._no_size_until = 0.0  # the server did not report a size: do not ask again yet
        #: Conversation digest -> the last prompts that had it. Chats that start with
        #: the same words share a digest and differ in their system message.
        self._sent: OrderedDict[str, list[SentPrompt]] = OrderedDict()

    async def acompletion(self, model, messages, tools, **kwargs):
        call = self._call(messages, tools or [])
        await self._check_before(call)
        try:
            response = await super().acompletion(model, messages, tools, **kwargs)
        except Exception as exc:
            self._raise_if_refused(exc)
            raise
        if kwargs.get("stream"):
            return self._checked_stream(call, response)
        choices = getattr(response, "choices", None) or []
        await self._check_after(call, getattr(response, "usage", None),
                                getattr(response, "model", None),
                                choices[0].finish_reason if choices else None)
        return response

    async def _checked_stream(self, call: _Call, response: Any) -> AsyncIterator[Any]:
        usage = served = finish = None
        try:
            async for part in response:
                usage = getattr(part, "usage", None) or usage
                served = getattr(part, "model", None) or served
                choices = getattr(part, "choices", None) or []
                finish = (choices[0].finish_reason if choices else None) or finish
                yield part
        except Exception as exc:
            self._raise_if_refused(exc)
            raise
        await self._check_after(call, usage, served, finish)

    # -- the two checks ------------------------------------------------------

    async def _check_before(self, call: _Call) -> None:
        # One system and one user message: LM Studio refuses these if they do not
        # fit, and cuts only longer conversations.
        if len(call.messages) <= 2:
            return
        call.base, call.added = next_prompt(call.sent, call.messages, call.tools)
        call.window = self._window
        if call.window and call.need + reply_room(call.window) <= call.window:
            return  # far from the limit; the size is looked up again after the answer
        call.window = await self._loaded_size()
        if not call.window:
            return
        room = reply_room(call.window)
        if call.need + room <= call.window:
            return
        # It may not fit. The server counts the new text itself, alone.
        if call.base + room <= call.window:
            call.counted = await self._count(call.added)
        if call.need + room > call.window:
            raise self._full(call.window, f"the next prompt (up to {call.need} tokens) "
                             "leaves no room for a reply")

    async def _check_after(self, call: _Call, usage: Any, served: Optional[str],
                           finish: Optional[str]) -> None:
        used = int(getattr(usage, "prompt_tokens", 0) or 0)
        if not used:
            return
        self._served = served or self._served
        window = call.window
        self._window = None
        if time.monotonic() >= self._no_size_until:
            # Loaded by this call, reloaded, or served by another instance.
            self._window = await self._size_of(self._served)
            window = self._window or window
            if not window:
                self._size_unknown()
        if window and window < call.need and window != call.window:
            # Another size than the one checked. The new text may be far shorter than
            # its bytes, so let the server count it before giving up the answer.
            if not call.counted and call.base < window:
                call.counted = await self._count(call.added)
            if window < call.need:
                raise self._full(window, "a smaller loaded copy answered, so part of the "
                                 "conversation may have been dropped")
        if len(call.messages) > 2 and self._cut(call, used, window or 0):
            raise self._full(window, f"the model read only {used} tokens of a longer "
                             "conversation, so part of it was dropped and the answer was "
                             "not used")
        out = int(getattr(usage, "completion_tokens", 0) or 0)
        if window and finish == "length" and used + out >= window:
            raise self._full(window, "the reply was stopped because the context filled up")
        now = SentPrompt(call.messages[0]["content"], len(call.messages) - 1, used)
        others = [s for s in self._sent.pop(call.key, []) if s.system != now.system]
        self._sent[call.key] = [*others[-7:], now]
        while len(self._sent) > _REMEMBERED:
            self._sent.popitem(last=False)

    def _cut(self, call: _Call, used: int, window: int) -> bool:
        """``context_cut``, allowing for chat templates that leave out earlier
        reasoning once the user writes again: the count then drops without a cut.
        That can only be reasoning since the user wrote last, so the prompt sent at
        that moment is still a fair comparison."""
        sent = call.sent
        first_new = 1 + sent.messages
        if any(m["role"] == "user" for m in call.messages[first_new:]):
            asked = max((i for i in range(1, first_new) if call.messages[i]["role"] == "user"),
                        default=0)
            old = sum(call.reasoning[asked + 1:first_new])
            if old:
                # Without that prompt, a token is at least a byte.
                sent = (_closest([s for s in call.earlier if s.messages <= asked], sent.system)
                        or SentPrompt(sent.system, sent.messages, max(0, sent.tokens - old)))
        new = sum(call.reasoning[1 + call.sent.messages:])
        messages = [{**m, "content": m["content"][: len(m["content"]) - len(m["reasoning"])]}
                    for m in call.messages]
        return context_cut(sent, messages, call.tools, window, used,
                           0 if new else call.counted)

    # -- the server ----------------------------------------------------------

    async def _size_of(self, model_id: str) -> Optional[int]:
        return await asyncio.to_thread(self._provider.loaded_context, model_id)

    async def _loaded_size(self) -> Optional[int]:
        if time.monotonic() < self._no_size_until:
            return None
        size = await self._size_of(self._served)
        if size:
            return size
        # Not loaded yet, or loaded under another identifier. One tiny request makes
        # the server load it and name the copy that answers.
        try:
            reply = await asyncio.to_thread(
                self._provider.generate, self._model_id,
                [{"role": "user", "content": "hi"}], None, {"max_tokens": 1})
        except Exception as exc:  # noqa: BLE001 — the real call reports the problem
            logger.debug("could not load %s: %s", self._model_id, type(exc).__name__)
            return None
        self._served = reply.raw.get("served_model") or self._model_id
        size = await self._size_of(self._served)
        if not size:
            self._size_unknown()
        return size

    def _size_unknown(self) -> None:
        """Another kind of server, or a failed lookup. Answers are still compared
        with what was sent."""
        self._no_size_until = time.monotonic() + _RETRY_SIZE_S
        logger.info("the context size %s is loaded with is not known", self._model_id)

    async def _count(self, text: str) -> int:
        try:
            reply = await asyncio.to_thread(
                self._provider.generate, self._model_id,
                [{"role": "user", "content": text}], None, {"max_tokens": 1})
        except Exception as exc:
            self._raise_if_refused(exc)
            raise
        return int(reply.usage.get("input") or 0)

    def _raise_if_refused(self, exc: Exception) -> None:
        body = getattr(getattr(exc, "response", None), "text", "") or ""
        window = refused_size(f"{exc} {body}")
        if window:
            raise self._full(window, "the server refused it as too long") from exc

    def _full(self, window: Optional[int], why: str) -> ContextFullError:
        size = f"which is loaded with {window} tokens" if window else "as it is loaded now"
        return ContextFullError(
            f"This conversation is too long for {self._model_id}, {size}: {why}. Start a new "
            "chat (reload the page). For longer chats, load the model with a larger context "
            f"(`lms load {self._model_id} --context-length <tokens>`).")

    # -- the conversation ----------------------------------------------------

    def _call(self, messages: list, tools: list) -> _Call:
        plain = [_plain(m) for m in messages]
        if not plain or plain[0]["role"] != "system":
            plain.insert(0, {"role": "system", "content": "", "reasoning": ""})
        # A conversation only grows, so an earlier prompt is a prefix of this one. The
        # system message may change (ADK fills in state) and is compared separately.
        digest = hashlib.sha256(json.dumps(tools, sort_keys=True, default=str).encode())
        earlier: list[SentPrompt] = []
        for m in plain[1:]:
            digest.update(json.dumps(m, sort_keys=True).encode())
            earlier += self._sent.get(digest.hexdigest(), [])
        sent = _closest(earlier, plain[0]["content"]) or SentPrompt()
        return _Call(plain, [len(m["reasoning"].encode("utf-8", "replace")) for m in plain],
                     json.loads(json.dumps(tools, default=str)), digest.hexdigest(), earlier, sent)


def _closest(prompts: list[SentPrompt], system: str) -> Optional[SentPrompt]:
    """The one whose system message differs least, and of those the longest. Other
    chats may have started with the same words."""
    return min(prompts, key=lambda s: (_changed(s.system, system), -s.messages), default=None)


def _changed(old: str, new: str) -> int:
    """Characters outside the start and the end that both texts share."""
    if old == new:
        return 0
    start = len(os.path.commonprefix([old, new]))
    end = len(os.path.commonprefix([old[start:][::-1], new[start:][::-1]]))
    return len(old) + len(new) - 2 * (start + end)


def _plain(message: Any) -> dict:
    """Role and text of a LiteLLM message; the reasoning is the end of the text."""
    get = message.get if isinstance(message, dict) else lambda k: getattr(message, k, None)
    content = get("content") or ""
    if not isinstance(content, str):  # images and files are not counted
        content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    reasoning = str(get("reasoning_content") or "")
    plain = {"role": str(get("role")), "content": content + reasoning, "reasoning": reasoning}
    if get("tool_calls"):
        plain["tool_calls"] = json.loads(json.dumps(get("tool_calls"), default=str))
    return plain
