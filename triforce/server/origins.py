"""Which web origins may open the UI WebSocket.

The server listens on loopback, but any page in the user's browser can try to
open ``ws://127.0.0.1:8420/ws``. Browsers do not block that; they only send the
page's ``Origin``, and the server has to refuse the ones it does not know.
This matters most when the chat can start DurableHand tasks.

- No ``Origin`` header: a non-browser client (a script, the selftest). Allowed:
  a local process can already do whatever the user can.
- ``DANTE_UI_ALLOWED_ORIGINS`` (comma-separated) replaces the default list.
- Default: the Vite dev and preview servers, plus ``file://`` for the packaged
  desktop shell. ``file://`` is also the origin of any HTML file opened from
  disk, so it is left out when the chat backend is DurableHand; add it to
  ``DANTE_UI_ALLOWED_ORIGINS`` to accept that.
"""

from __future__ import annotations

import os

DEV_ORIGINS = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://localhost:4173",
)
FILE_ORIGIN = "file://"


def allowed_origins(env=None) -> tuple[str, ...]:
    env = os.environ if env is None else env
    raw = str(env.get("DANTE_UI_ALLOWED_ORIGINS", ""))
    explicit = tuple(o.strip().rstrip("/").lower() if o.strip().lower() != FILE_ORIGIN
                     else FILE_ORIGIN for o in raw.split(",") if o.strip())
    if explicit:
        return explicit
    from triforce.server.durablehand import chat_backend_is_durablehand

    if chat_backend_is_durablehand(env):
        return DEV_ORIGINS
    return DEV_ORIGINS + (FILE_ORIGIN,)


def origin_allowed(origin: str | None, env=None) -> bool:
    if origin is None or origin == "":
        return True
    value = origin.strip().lower()
    if value != FILE_ORIGIN:
        value = value.rstrip("/")
    return value in allowed_origins(env)
