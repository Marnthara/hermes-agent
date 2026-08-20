"""Deny-capable authorization gate that runs before any inference byte leaves.

The ``pre_llm_call`` plugin hook cannot serve this purpose: its return value is
read only as ``{"context": ...}`` and injected into the prompt, and the block that
fires it swallows every exception (``agent/turn_context.py``). A hook that raises
to stop a turn is therefore ignored. Observability is not authorization.

This module adds the missing seam. A deployment that needs to *refuse* inference —
prepaid-only accounts, per-request spend authorization, data-class ceilings —
registers one gate. The gate sees the fully built ``api_kwargs`` at the moment the
payload exists and **before any client is constructed or any socket opens**, and
may deny.

Two properties the caller can rely on:

* **Default is transparent.** No gate registered → every call proceeds unchanged.
  Nothing in the upstream data path moves for deployments that do not opt in.
* **Registered means fail-closed.** Once a gate is registered, a gate that raises
  DENIES the call. It never degrades into "allow because the check broke" — that
  would make the gate a suggestion, which is the exact defect it exists to fix.

Authorization happens **once per request**. Entry points that delegate to another
entry point must not re-authorize: one request must produce one authorization, so
that an authorization record can be matched 1:1 against a provider invocation.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class InferenceDenied(RuntimeError):
    """Raised instead of contacting the provider when the gate refuses.

    Carries no payload by design: the reason belongs in the deployment's own
    audit record, not in an exception string that may be echoed to a user.
    """


#: Registered gate, or ``None`` for upstream behaviour. Module-level because the
#: data path reaches it from worker threads that hold no reference to the app.
_gate: Optional[Callable[..., Any]] = None
_gate_lock = threading.Lock()


def set_inference_gate(callback: Callable[..., Any]) -> None:
    """Install the process-wide gate. Passing ``None`` is rejected — use ``clear``.

    Registering twice replaces the previous gate; deployments own their own
    composition, and silently chaining two gates would hide one of them.
    """
    if callback is None:
        raise ValueError("use clear_inference_gate() to remove the gate")
    if not callable(callback):
        raise TypeError("inference gate must be callable")
    global _gate
    with _gate_lock:
        _gate = callback
    logger.info("inference gate registered: %s", getattr(callback, "__name__", callback))


def clear_inference_gate() -> None:
    global _gate
    with _gate_lock:
        _gate = None


def get_inference_gate() -> Optional[Callable[..., Any]]:
    return _gate


def authorize_inference(agent: Any, api_kwargs: dict) -> None:
    """Authorize one inference request, or raise ``InferenceDenied``.

    Called at the top of each API entry point that actually reaches a provider.
    A no-op when no gate is registered.

    The gate receives the agent and the built kwargs and returns a truthy value to
    allow. Anything else — a falsey return or any exception — denies. Denying on
    exception is deliberate: a gate that cannot decide has not authorized, and
    "cannot decide" must never be spelled "proceed".
    """
    gate = _gate
    if gate is None:
        return
    try:
        allowed = gate(agent=agent, api_kwargs=api_kwargs)
    except InferenceDenied:
        raise
    except Exception as exc:
        logger.error("inference gate failed — denying request: %s", exc)
        raise InferenceDenied("inference gate failed") from exc
    if not allowed:
        raise InferenceDenied("inference gate denied the request")
