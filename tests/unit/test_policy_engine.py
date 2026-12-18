"""Tests for the Policy Engine."""

from repoforge_core.tools.policy import PolicyDecision, PolicyEngine, RiskLevel


class TestPolicyEngine:
    def test_read_tools_allowed(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate("repository.read_file", RiskLevel.READ, {"path": "test.py"})
        assert result.allowed

    def test_write_tools_require_approval(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate("workspace.apply_patch", RiskLevel.WRITE, {"patch": "..."})
        assert result.decision == PolicyDecision.REQUIRE_APPROVAL
        assert result.requires_approval

    def test_execute_tools_require_approval(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate("workspace.run_tests", RiskLevel.EXECUTE, {"target": "tests/"})
        assert result.decision == PolicyDecision.REQUIRE_APPROVAL

    def test_network_tools_require_approval(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate(
            "http_request", RiskLevel.NETWORK, {"url": "https://api.example.com"}
        )
        assert result.decision == PolicyDecision.REQUIRE_APPROVAL

    def test_destructive_tools_denied(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate("workspace.delete_file", RiskLevel.WRITE, {"path": "test.py"})
        assert result.denied

    def test_destructive_tools_denied_reason(self) -> None:
        engine = PolicyEngine()
        result = engine.evaluate("git.force_push", RiskLevel.WRITE, {})
        assert result.denied
        assert "denied" in result.reason.lower()
