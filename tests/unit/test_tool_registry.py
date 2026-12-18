"""Tests for tool registry."""

from repoforge_core.tools.policy import RiskLevel
from repoforge_core.tools.registry import TOOL_SPECS, ToolRegistry


class TestToolRegistry:
    def test_get_existing_tool(self) -> None:
        registry = ToolRegistry()
        spec = registry.get("repository.read_file")
        assert spec is not None
        assert spec.name == "repository.read_file"
        assert spec.risk == RiskLevel.READ

    def test_get_missing_tool(self) -> None:
        registry = ToolRegistry()
        spec = registry.get("nonexistent.tool")
        assert spec is None

    def test_list_allowed_filters_correctly(self) -> None:
        registry = ToolRegistry()
        allowed = registry.list_allowed(("repository.read_file",))
        assert len(allowed) == 1
        assert allowed[0].name == "repository.read_file"

    def test_list_allowed_only_permitted(self) -> None:
        registry = ToolRegistry()
        full_count = len(registry.list_allowed(tuple(TOOL_SPECS.keys())))
        subset = registry.list_allowed(("repository.read_file", "repository.get_structure"))
        assert len(subset) <= full_count
        assert len(subset) == 2

    def test_register_new_tool(self) -> None:
        from repoforge_core.tools.registry import IdempotencyKind, ToolSpec

        registry = ToolRegistry()
        new_spec = ToolSpec(
            name="custom.test_tool",
            description="A test tool",
            input_schema={},
            output_schema={},
            risk=RiskLevel.READ,
            idempotency=IdempotencyKind.SAFE,
        )
        registry.register(new_spec)
        assert registry.get("custom.test_tool") is not None

    def test_all_tools_have_schemas(self) -> None:
        for name, spec in TOOL_SPECS.items():
            assert spec.input_schema is not None, f"{name} missing input_schema"
            assert spec.output_schema is not None, f"{name} missing output_schema"
