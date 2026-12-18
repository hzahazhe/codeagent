"""Tests for event creation and properties."""

from uuid import UUID

from repoforge_core.runs.events import RunEvent


class TestRunEvent:
    def test_create_event(self) -> None:
        run_id = UUID("12345678-1234-1234-1234-123456789abc")
        event = RunEvent.create(
            run_id=run_id,
            seq=1,
            event_type="run.started",
            payload={"mode": "bug_fix"},
        )
        assert event.run_id == run_id
        assert event.seq == 1
        assert event.type == "run.started"
        assert event.payload["mode"] == "bug_fix"
        assert event.visibility == "user"
        assert event.schema_version == 1

    def test_event_is_frozen(self) -> None:
        event = RunEvent(seq=5)
        try:
            event.seq = 10
            raise AssertionError("Should have raised")
        except Exception:
            pass

    def test_lifecycle_event_types(self) -> None:
        from repoforge_core.runs.events import LIFECYCLE_EVENTS

        assert "run.started" in LIFECYCLE_EVENTS
        assert "run.completed" in LIFECYCLE_EVENTS
        assert "run.queued" in LIFECYCLE_EVENTS

    def test_node_event_types(self) -> None:
        from repoforge_core.runs.events import NODE_EVENTS

        assert "node.started" in NODE_EVENTS
        assert "node.completed" in NODE_EVENTS
