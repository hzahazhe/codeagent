"""Tests for the Run state machine."""

import pytest
from repoforge_core.runs.domain import Run, RunStateMachine, RunStatus


class TestRunStateMachine:
    def test_queued_to_running_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.QUEUED, RunStatus.RUNNING)

    def test_queued_to_succeeded_not_allowed(self) -> None:
        assert not RunStateMachine.can_transition(RunStatus.QUEUED, RunStatus.SUCCEEDED)

    def test_running_to_waiting_approval_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.RUNNING, RunStatus.WAITING_APPROVAL)

    def test_waiting_approval_to_running_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.WAITING_APPROVAL, RunStatus.RUNNING)

    def test_waiting_approval_to_cancelled_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.WAITING_APPROVAL, RunStatus.CANCELLED)

    def test_terminal_states_immutable(self) -> None:
        for status in [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]:
            for target in RunStatus:
                if status != target:
                    assert not RunStateMachine.can_transition(status, target)

    def test_is_terminal(self) -> None:
        assert RunStateMachine.is_terminal(RunStatus.SUCCEEDED)
        assert RunStateMachine.is_terminal(RunStatus.FAILED)
        assert RunStateMachine.is_terminal(RunStatus.CANCELLED)
        assert not RunStateMachine.is_terminal(RunStatus.RUNNING)

    def test_queued_to_cancelled_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.QUEUED, RunStatus.CANCELLED)

    def test_running_to_paused_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.RUNNING, RunStatus.PAUSED)

    def test_paused_to_running_allowed(self) -> None:
        assert RunStateMachine.can_transition(RunStatus.PAUSED, RunStatus.RUNNING)


class TestRun:
    def test_default_status_is_queued(self) -> None:
        run = Run()
        assert run.status == RunStatus.QUEUED

    def test_valid_transition(self) -> None:
        run = Run()
        run.transition_to(RunStatus.RUNNING)
        assert run.status == RunStatus.RUNNING

    def test_invalid_transition_raises(self) -> None:
        run = Run()
        run.transition_to(RunStatus.RUNNING)
        run.transition_to(RunStatus.SUCCEEDED)
        with pytest.raises(ValueError):
            run.transition_to(RunStatus.RUNNING)
