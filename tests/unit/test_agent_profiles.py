"""Tests for agent profiles."""

from repoforge_core.agents.profiles import (
    ALL_AGENT_PROFILES,
    CODING_AGENT,
    RESEARCH_AGENT,
    REVIEW_AGENT,
    TEST_AGENT,
)


class TestAgentProfiles:
    def test_all_have_keys(self) -> None:
        for key, profile in ALL_AGENT_PROFILES.items():
            assert profile.key == key

    def test_research_agent_has_read_tools_only(self) -> None:
        from repoforge_core.tools.registry import TOOL_SPECS

        for tool_name in RESEARCH_AGENT.allowed_tools:
            spec = TOOL_SPECS.get(tool_name)
            if spec:
                from repoforge_core.tools.policy import RiskLevel

                assert spec.risk == RiskLevel.READ, (
                    f"Research agent should only use READ tools, got {spec.risk} for {tool_name}"
                )

    def test_coding_agent_has_write_tools(self) -> None:
        write_tools = [
            t for t in CODING_AGENT.allowed_tools if "write" in t.lower() or "patch" in t.lower()
        ]
        assert len(write_tools) > 0, "Coding agent should have at least one write tool"

    def test_test_agent_has_execute_tools(self) -> None:
        exec_tools = [
            t for t in TEST_AGENT.allowed_tools if "test" in t.lower() or "run" in t.lower()
        ]
        assert len(exec_tools) > 0, "Test agent should have at least one execute tool"

    def test_review_agent_read_only(self) -> None:
        assert "workspace.apply_patch" not in REVIEW_AGENT.allowed_tools
        assert "workspace.run_tests" not in REVIEW_AGENT.allowed_tools
