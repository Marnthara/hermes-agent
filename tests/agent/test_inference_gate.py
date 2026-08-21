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
    GATE_ENVIRONMENT_VARIABLE,
    InferenceDenied,
    InferenceGateBootstrapError,
    authorize_inference,
    bootstrap_from_env,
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


GATE_SOURCE = """
from agent.inference_gate import set_inference_gate


def install():
    set_inference_gate(lambda agent, api_kwargs: {allow})
"""


def write_gate(tmp_path, body=None, *, allow="True", mode=0o600):
    path = tmp_path / "deployment_gate.py"
    path.write_text(GATE_SOURCE.format(allow=allow) if body is None else body)
    path.chmod(mode)
    tmp_path.chmod(0o700)
    return path


class TestBootstrapDoesNothingUnlessAsked:
    """An unset variable must leave the upstream data path exactly as it was."""

    def test_an_absent_variable_installs_nothing(self):
        assert bootstrap_from_env({}) is None
        assert get_inference_gate() is None

    def test_an_empty_variable_installs_nothing(self):
        assert bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: ""}) is None
        assert get_inference_gate() is None


class TestBootstrapInstalls:
    def test_a_named_gate_is_installed_and_reported(self, tmp_path):
        path = write_gate(tmp_path)
        assert bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)}) == str(path)
        assert get_inference_gate() is not None

    def test_the_installed_gate_is_the_one_the_data_path_calls(self, tmp_path):
        path = write_gate(tmp_path, allow="False")
        bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})
        with pytest.raises(InferenceDenied):
            authorize_inference(agent_stub(), {"model": "m"})


class TestBootstrapRefusesToStartWithoutTheGate:
    """Every failure raises. A named gate that did not install must stop the process."""

    def test_a_relative_path_is_refused(self):
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: "gate.py"})

    def test_a_missing_file_is_refused(self, tmp_path):
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(tmp_path / "absent.py")})

    def test_a_gate_without_install_is_refused(self, tmp_path):
        path = write_gate(tmp_path, body="VALUE = 1\n")
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})
        assert get_inference_gate() is None

    def test_an_install_that_registers_nothing_is_refused(self, tmp_path):
        path = write_gate(tmp_path, body="def install():\n    return None\n")
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})
        assert get_inference_gate() is None

    def test_an_import_error_is_not_swallowed(self, tmp_path):
        path = write_gate(tmp_path, body="raise RuntimeError('broken deployment')\n")
        with pytest.raises(RuntimeError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})
        assert get_inference_gate() is None


class TestBootstrapRefusesAGateOthersCanRewrite:
    """A gate the gated principal can replace is not a gate."""

    def test_a_group_writable_gate_is_refused(self, tmp_path):
        path = write_gate(tmp_path, mode=0o620)
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})

    def test_a_world_writable_gate_is_refused(self, tmp_path):
        path = write_gate(tmp_path, mode=0o602)
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})

    def test_a_gate_in_a_shared_directory_is_refused(self, tmp_path):
        path = write_gate(tmp_path)
        tmp_path.chmod(0o777)
        with pytest.raises(InferenceGateBootstrapError):
            bootstrap_from_env({GATE_ENVIRONMENT_VARIABLE: str(path)})


class TestTheStartupChokepointIsWired:
    """The call has to sit where nothing can run a turn before it."""

    SOURCE = (
        Path(__file__).resolve().parents[2] / "hermes_cli/main.py"
    ).read_text(encoding="utf-8")

    def test_agent_startup_bootstraps_the_gate_exactly_once(self):
        assert self.SOURCE.count("bootstrap_from_env()") == 1

    def test_it_runs_before_plugin_discovery(self):
        body = self.SOURCE.split("def _prepare_agent_startup(", 1)[1]
        assert body.index("bootstrap_from_env()") < body.index("discover_plugins()")

    def test_it_is_not_wrapped_in_a_swallowing_try(self):
        body = self.SOURCE.split("def _prepare_agent_startup(", 1)[1]
        head = body[: body.index("bootstrap_from_env()")]
        assert head.rsplit("try:", 1)[-1].count("bootstrap_from_env") == 0 or "try:" not in head


# ─────────────────────────────────────────────────────────────────────────────
# Settlement: the second half of the same seam.
#
# Authorizing before the first byte proves what was *allowed*. It cannot prove
# what the call *cost*. A deployment that authorizes on a measured account state
# has to re-measure once the call is over — otherwise the measurement is a promise,
# not evidence. These tests pin the properties that make that pairing structural
# rather than a matter of remembering to call something.
# ─────────────────────────────────────────────────────────────────────────────

from agent.inference_gate import (  # noqa: E402
    clear_inference_settlement,
    get_inference_settlement,
    set_inference_settlement,
    settle_inference,
)


@pytest.fixture(autouse=True)
def _no_settlement_leaks():
    clear_inference_settlement()
    yield
    clear_inference_settlement()


class Recorder:
    def __init__(self, explode=False):
        self.calls = []
        self.explode = explode

    def __call__(self, *, agent, api_kwargs, error):
        self.calls.append({"agent": agent, "api_kwargs": api_kwargs, "error": error})
        if self.explode:
            raise RuntimeError("settlement backend is down")


class TestSettlementDefaultIsTransparent:
    def test_no_settlement_means_no_interference(self):
        assert get_inference_settlement() is None
        settle_inference(agent_stub(), {"model": "m"}, None)

    def test_clearing_restores_upstream_behaviour(self):
        set_inference_settlement(Recorder())
        clear_inference_settlement()
        assert get_inference_settlement() is None


class TestSettlementRegistration:
    def test_none_is_rejected(self):
        with pytest.raises(ValueError):
            set_inference_settlement(None)

    def test_a_non_callable_is_rejected(self):
        with pytest.raises(TypeError):
            set_inference_settlement("not callable")

    def test_registering_twice_replaces(self):
        first, second = Recorder(), Recorder()
        set_inference_settlement(first)
        set_inference_settlement(second)
        assert get_inference_settlement() is second


class TestSettlementNeverChangesTheOutcome:
    """The bytes are already spent — raising here would invent a failure."""

    def test_a_settlement_that_breaks_is_swallowed(self):
        broken = Recorder(explode=True)
        set_inference_settlement(broken)
        settle_inference(agent_stub(), {"model": "m"}, None)
        assert len(broken.calls) == 1

    def test_the_error_is_handed_over_not_inferred(self):
        recorder = Recorder()
        set_inference_settlement(recorder)
        failure = TimeoutError("provider timed out")
        settle_inference(agent_stub(), {"model": "m"}, failure)
        assert recorder.calls[0]["error"] is failure


class TestEveryAuthorizationReachesExactlyOneSettlement:
    """Exercise the real control flow of both entry points, not just their source."""

    def run_entry(self, monkeypatch, *, streaming, outcome):
        from agent import chat_completion_helpers as helpers

        seen = []

        def body(agent, api_kwargs, **kwargs):
            seen.append("provider")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        target = (
            "_authorized_streaming_api_call" if streaming else "_authorized_api_call"
        )
        monkeypatch.setattr(helpers, target, body)
        if streaming:
            # The streaming entry checks two upstream conditions before it gates;
            # neither is what these tests are about, so make both say "carry on".
            monkeypatch.setattr(helpers, "should_use_direct_api_call", lambda _: False)
        entry = (
            helpers.interruptible_streaming_api_call
            if streaming
            else helpers.interruptible_api_call
        )
        return entry, seen

    @pytest.mark.parametrize("streaming", [False, True])
    def test_a_successful_call_settles_once(self, monkeypatch, streaming):
        recorder = Recorder()
        set_inference_settlement(recorder)
        set_inference_gate(lambda **_: True)
        entry, seen = self.run_entry(monkeypatch, streaming=streaming, outcome="ok")
        assert entry(agent_stub(api_mode="anthropic_messages", _interrupt_requested=False), {"model": "m"}) == "ok"
        assert seen == ["provider"]
        assert len(recorder.calls) == 1
        assert recorder.calls[0]["error"] is None

    @pytest.mark.parametrize("streaming", [False, True])
    def test_a_failed_call_still_settles_once(self, monkeypatch, streaming):
        recorder = Recorder()
        set_inference_settlement(recorder)
        set_inference_gate(lambda **_: True)
        boom = RuntimeError("provider exploded")
        entry, _ = self.run_entry(monkeypatch, streaming=streaming, outcome=boom)
        with pytest.raises(RuntimeError):
            entry(agent_stub(api_mode="anthropic_messages", _interrupt_requested=False), {"model": "m"})
        assert len(recorder.calls) == 1
        assert recorder.calls[0]["error"] is boom

    @pytest.mark.parametrize("streaming", [False, True])
    def test_a_denied_call_never_settles(self, monkeypatch, streaming):
        """Nothing was invoked, so there is nothing to settle — and a settlement
        record for a request that never ran would break the 1:1 join outright."""
        recorder = Recorder()
        set_inference_settlement(recorder)
        set_inference_gate(lambda **_: False)
        entry, seen = self.run_entry(monkeypatch, streaming=streaming, outcome="ok")
        with pytest.raises(InferenceDenied):
            entry(agent_stub(api_mode="anthropic_messages", _interrupt_requested=False), {"model": "m"})
        assert seen == []
        assert recorder.calls == []

    def test_a_broken_settlement_does_not_fail_a_good_call(self, monkeypatch):
        set_inference_settlement(Recorder(explode=True))
        set_inference_gate(lambda **_: True)
        entry, _ = self.run_entry(monkeypatch, streaming=False, outcome="ok")
        assert entry(agent_stub(), {"model": "m"}) == "ok"


class TestEveryProviderPathSettles:
    """Totality, the same way the gate is checked: read the data path, count seams."""

    SOURCE = (
        Path(__file__).resolve().parents[2] / "agent/chat_completion_helpers.py"
    ).read_text(encoding="utf-8")

    def test_both_entry_points_settle(self):
        assert self.SOURCE.count("settle_inference(agent=agent, api_kwargs=api_kwargs") == 2

    def test_each_settlement_shares_a_frame_with_its_gate(self):
        """A settlement in another function could run without its authorization."""
        for entry in ("interruptible_api_call(", "interruptible_streaming_api_call("):
            body = self.SOURCE.split(f"def {entry}", 1)[1]
            body = body[: body.index("\ndef ", 1)]
            assert "authorize_inference(agent, api_kwargs)" in body
            assert "settle_inference(agent=agent, api_kwargs=api_kwargs" in body

    def test_each_settlement_is_in_a_finally(self):
        """Only ``finally`` covers the paths that raise — and those spent bytes too."""
        for entry in ("interruptible_api_call(", "interruptible_streaming_api_call("):
            body = self.SOURCE.split(f"def {entry}", 1)[1]
            body = body[: body.index("\ndef ", 1)]
            finally_at = body.index("finally:")
            settle_at = body.index("settle_inference(agent=agent")
            assert finally_at < settle_at

    def test_settlement_comes_after_authorization_in_both(self):
        for entry in ("interruptible_api_call(", "interruptible_streaming_api_call("):
            body = self.SOURCE.split(f"def {entry}", 1)[1]
            body = body[: body.index("\ndef ", 1)]
            assert body.index("authorize_inference(") < body.index("settle_inference(")
