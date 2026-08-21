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

The same seam has a second half. Authorizing before the first byte proves what was
*allowed*; it cannot prove what the call *cost*. A deployment that authorizes on a
measured account state has to re-measure once the call is over, or the measurement
is a promise rather than evidence. ``settle_inference`` runs after the response or
the error, in the same frame that authorized, so settlements pair 1:1 with
authorizations by construction rather than by bookkeeping.

Settlement never changes the outcome of the call: the bytes have already been sent
and received, and raising there would turn a completed call into a failed one while
leaving the spend real. A settlement that cannot be recorded is therefore logged and
dropped **here** — and the deployment's ledger, which knows an authorization is
outstanding, is what turns that silence into an unresolved record. Absence has to be
visible on the side that keeps the evidence, not swallowed on the side that spends.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import stat
import threading
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


#: Absolute path of a Python file exposing ``install()``. Unset → upstream behaviour.
GATE_ENVIRONMENT_VARIABLE = "HERMES_INFERENCE_GATE"


class InferenceGateBootstrapError(RuntimeError):
    """Raised when a deployment asked for a gate and did not get one.

    Never downgraded to a warning: a process that was told to authorize and
    started without the authorizer is exactly the state the gate exists to
    prevent, and it would look identical to a healthy process from outside.
    """


class InferenceDenied(RuntimeError):
    """Raised instead of contacting the provider when the gate refuses.

    Carries no payload by design: the reason belongs in the deployment's own
    audit record, not in an exception string that may be echoed to a user.
    """


#: Registered gate, or ``None`` for upstream behaviour. Module-level because the
#: data path reaches it from worker threads that hold no reference to the app.
_gate: Optional[Callable[..., Any]] = None
_gate_lock = threading.Lock()

#: Registered settlement, or ``None``. Separate from the gate on purpose: a
#: deployment may authorize without settling (nothing to measure), but one that
#: settles without authorizing has nothing to pair the settlement with.
_settlement: Optional[Callable[..., Any]] = None
_settlement_lock = threading.Lock()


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


def set_inference_settlement(callback: Callable[..., Any]) -> None:
    """Install the process-wide settlement. Passing ``None`` is rejected."""
    if callback is None:
        raise ValueError("use clear_inference_settlement() to remove the settlement")
    if not callable(callback):
        raise TypeError("inference settlement must be callable")
    global _settlement
    with _settlement_lock:
        _settlement = callback
    logger.info(
        "inference settlement registered: %s", getattr(callback, "__name__", callback)
    )


def clear_inference_settlement() -> None:
    global _settlement
    with _settlement_lock:
        _settlement = None


def get_inference_settlement() -> Optional[Callable[..., Any]]:
    return _settlement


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


def settle_inference(agent: Any, api_kwargs: dict, error: Optional[BaseException]) -> None:
    """Close out one authorized request after its response or error.

    A no-op when no settlement is registered. Called from the same frame that
    called :func:`authorize_inference`, in a ``finally``, so every authorization
    reaches exactly one settlement attempt — including the paths that raise.

    ``error`` is the exception that ended the call, or ``None`` on success. It is
    passed rather than inferred so the deployment can tell "the provider answered"
    from "the provider failed" without guessing from side effects.

    Deliberately swallows every exception. See the module docstring: the call is
    already over, and the only honest failure mode is an authorization that never
    got a settlement, which the deployment's own ledger reports as unresolved.
    """
    settlement = _settlement
    if settlement is None:
        return
    try:
        settlement(agent=agent, api_kwargs=api_kwargs, error=error)
    except Exception as exc:
        logger.error("inference settlement failed — leaving it unresolved: %s", exc)


def _refuses_shared_write(path: Path) -> None:
    """Refuse a gate file that someone other than its owner can rewrite.

    The environment variable names code that this process will execute, so the
    value is only as trustworthy as the file it points at. In the deployment this
    was built for, both the unit file that sets the variable and the gate file are
    root-owned and the sandboxed service user can write to neither. This check
    makes that property enforced rather than assumed: a group- or world-writable
    gate — or one sitting in a group- or world-writable directory — means the
    principal being gated could replace the gate, which is not a gate.
    """
    for candidate in (path, path.parent):
        mode = candidate.stat().st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise InferenceGateBootstrapError(
                f"inference gate path is writable beyond its owner: {candidate}"
            )


def bootstrap_from_env(environ: Optional[dict] = None) -> Optional[str]:
    """Install the gate named by ``HERMES_INFERENCE_GATE``; do nothing when unset.

    Returns the path that was installed, or ``None`` when no gate was requested.
    Every failure raises: a deployment that names a gate must not run without it.

    The module is loaded from an absolute path rather than an importable name so
    the gate does not have to live inside the pinned core checkout — the checkout
    is verified against a signed commit, and a deployment file dropped into it
    would break that verification for no benefit.
    """
    source = (os.environ if environ is None else environ).get(GATE_ENVIRONMENT_VARIABLE)
    if not source:
        return None
    path = Path(source)
    if not path.is_absolute():
        raise InferenceGateBootstrapError(
            f"{GATE_ENVIRONMENT_VARIABLE} must be an absolute path, got: {source}"
        )
    if not path.is_file():
        raise InferenceGateBootstrapError(f"inference gate file not found: {path}")
    _refuses_shared_write(path)
    spec = importlib.util.spec_from_file_location("hermes_deployment_inference_gate", path)
    if spec is None or spec.loader is None:
        raise InferenceGateBootstrapError(f"inference gate file is not importable: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    install = getattr(module, "install", None)
    if not callable(install):
        raise InferenceGateBootstrapError(f"inference gate exposes no install(): {path}")
    install()
    if get_inference_gate() is None:
        raise InferenceGateBootstrapError(
            f"inference gate install() registered nothing: {path}"
        )
    logger.info("inference gate bootstrapped from %s", path)
    return str(path)
