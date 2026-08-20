"""A registered gate must be able to REFUSE inference — not merely observe it.

The distinction this file defends: ``pre_llm_call`` reads a hook's return value only
as ``{"context": ...}`` and swallows every exception it raises, so a plugin cannot
stop a turn. Deployments that must not send a request until it is authorized (prepaid
accounts, per-request spend ceilings, data-class limits) have no seam there. These
tests pin the three properties that make ``inference_gate`` a different thing:

1. no gate registered → the data path is untouched;
2. a registered gate that refuses stops the call before a provider is contacted;
3. a registered gate that BREAKS also stops the call — "cannot decide" is never
   spelled "proceed".
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.inference_gate import (  # noqa: E402
    InferenceDenied,
    authorize_inference,
    clear_inference_gate,
    get_inference_gate,
    set_inference_gate,
)


@pytest.fixture(autouse=True)
def _no_gate_leaks():
    """The gate is process-wide — a leaked gate would silently arm other tests."""
    clear_inference_gate()
    yield
    clear_inference_gate()


def agent_stub(**overrides):
    agent = types.SimpleNamespace(
        api_mode="chat_completions", platform="telegram", provider="openai-codex"
    )
    for key, value in overrides.items():
        setattr(agent, key, value)
    return agent


class TestDefaultIsTransparent:
    def test_no_gate_means_no_interference(self):
        assert get_inference_gate() is None
        authorize_inference(agent_stub(), {"model": "m", "messages": []})

    def test_clearing_restores_upstream_behaviour(self):
        set_inference_gate(lambda **_: False)
        clear_inference_gate()
        authorize_inference(agent_stub(), {"model": "m"})


class TestARegisteredGateCanRefuse:
    def test_a_refusing_gate_stops_the_request(self):
        set_inference_gate(lambda **_: False)
        with pytest.raises(InferenceDenied):
            authorize_inference(agent_stub(), {"model": "m"})

    def test_an_allowing_gate_lets_the_request_through(self):
        set_inference_gate(lambda **_: True)
        authorize_inference(agent_stub(), {"model": "m"})

    def test_the_gate_sees_the_built_payload_not_a_summary(self):
        """A gate that cannot see the payload cannot bind an authorization to it."""
        seen = {}

        def gate(*, agent, api_kwargs):
            seen["agent"] = agent
            seen["kwargs"] = api_kwargs
            return True

        set_inference_gate(gate)
        kwargs = {"model": "gpt-5.6-luna", "messages": [{"role": "user", "content": "hi"}]}
        stub = agent_stub()
        authorize_inference(stub, kwargs)
        assert seen["agent"] is stub
        assert seen["kwargs"] is kwargs

    def test_a_gate_may_raise_its_own_denial(self):
        def gate(**_):
            raise InferenceDenied("policy said no")

        set_inference_gate(gate)
        with pytest.raises(InferenceDenied):
            authorize_inference(agent_stub(), {"model": "m"})


class TestFailClosed:
    """The property that separates a gate from a hook."""

    def test_a_broken_gate_denies_rather_than_being_ignored(self):
        def gate(**_):
            raise RuntimeError("guard store unreachable")

        set_inference_gate(gate)
        with pytest.raises(InferenceDenied):
            authorize_inference(agent_stub(), {"model": "m"})

    def test_the_original_failure_is_preserved_for_the_audit_trail(self):
        def gate(**_):
            raise RuntimeError("guard store unreachable")

        set_inference_gate(gate)
        with pytest.raises(InferenceDenied) as caught:
            authorize_inference(agent_stub(), {"model": "m"})
        assert isinstance(caught.value.__cause__, RuntimeError)

    def test_a_gate_returning_none_denies(self):
        """Forgetting to return is a mistake — it must not read as approval."""
        set_inference_gate(lambda **_: None)
        with pytest.raises(InferenceDenied):
            authorize_inference(agent_stub(), {"model": "m"})


class TestRegistration:
    def test_none_is_rejected_so_removal_is_always_explicit(self):
        with pytest.raises(ValueError):
            set_inference_gate(None)

    def test_a_non_callable_is_rejected_at_registration_not_at_request_time(self):
        with pytest.raises(TypeError):
            set_inference_gate("deny-everything")

    def test_registering_twice_replaces_rather_than_chains(self):
        calls = []
        set_inference_gate(lambda **_: calls.append("first") or True)
        set_inference_gate(lambda **_: calls.append("second") or True)
        authorize_inference(agent_stub(), {"model": "m"})
        assert calls == ["second"]


class TestEveryProviderPathIsGated:
    """Totality: every entry point that reaches a provider must call the gate.

    A path added later that forgets the call is invisible — the request simply
    goes out unauthorized. This test reads the data path and counts the seams
    instead of trusting that anyone remembered.
    """

    SOURCE = (
        Path(__file__).resolve().parents[2] / "agent/chat_completion_helpers.py"
    ).read_text(encoding="utf-8")

    def test_both_entry_points_authorize(self):
        assert self.SOURCE.count("authorize_inference(agent, api_kwargs)") == 2

    def test_the_non_streaming_entry_gates_before_it_can_dispatch_inline(self):
        """direct_api_call is reached from inside — gating after it would miss cron."""
        body = self.SOURCE.split("def interruptible_api_call(", 1)[1]
        gate_at = body.index("authorize_inference(agent, api_kwargs)")
        dispatch_at = body.index("return direct_api_call(agent, api_kwargs)")
        assert gate_at < dispatch_at

    def test_the_streaming_entry_gates_after_its_delegating_branches(self):
        """Delegating branches re-enter the gated entry — gating them twice would
        break the 1:1 match between an authorization and a provider invocation."""
        body = self.SOURCE.split("def interruptible_streaming_api_call(", 1)[1]
        gate_at = body.index("authorize_inference(agent, api_kwargs)")
        codex_delegate_at = body.index('if agent.api_mode == "codex_responses":')
        direct_delegate_at = body.index("if should_use_direct_api_call(agent):")
        assert gate_at > codex_delegate_at
        assert gate_at > direct_delegate_at
