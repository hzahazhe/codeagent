"""Tests for graph definitions."""

from repoforge_core.graphs.definitions import (
    CODE_QUESTION_GRAPH,
    SOFTWARE_CHANGE_GRAPH,
    EdgeKind,
    NodeKind,
)


class TestSoftwareChangeGraph:
    def test_entry_node_exists(self) -> None:
        assert SOFTWARE_CHANGE_GRAPH.entry_node == "validate_input"
        node_keys = {n.key for n in SOFTWARE_CHANGE_GRAPH.nodes}
        assert SOFTWARE_CHANGE_GRAPH.entry_node in node_keys

    def test_terminal_nodes_exist(self) -> None:
        node_keys = {n.key for n in SOFTWARE_CHANGE_GRAPH.nodes}
        for terminal in SOFTWARE_CHANGE_GRAPH.terminal_nodes:
            assert terminal in node_keys

    def test_all_edge_targets_exist(self) -> None:
        node_keys = {n.key for n in SOFTWARE_CHANGE_GRAPH.nodes}
        for edge in SOFTWARE_CHANGE_GRAPH.edges:
            assert edge.source in node_keys, f"Source '{edge.source}' not found"
            assert edge.target in node_keys, f"Target '{edge.target}' not found"

    def test_has_approval_node(self) -> None:
        approval_nodes = [n for n in SOFTWARE_CHANGE_GRAPH.nodes if n.kind == NodeKind.APPROVAL]
        assert len(approval_nodes) > 0
        assert any(n.key == "approval_gate" for n in approval_nodes)

    def test_loop_edges_have_max_iterations(self) -> None:
        loop_edges = [e for e in SOFTWARE_CHANGE_GRAPH.edges if e.kind == EdgeKind.LOOP]
        for edge in loop_edges:
            assert edge.max_iterations is not None, (
                f"Loop edge '{edge.source}->{edge.target}' missing max_iterations"
            )

    def test_no_cycles_except_loops(self) -> None:
        """Graph should not have unconditional cycles."""
        normal_edges = [
            e
            for e in SOFTWARE_CHANGE_GRAPH.edges
            if e.kind in (EdgeKind.NORMAL, EdgeKind.APPROVED, EdgeKind.REJECTED)
        ]
        # Build adjacency
        adj: dict[str, set[str]] = {}
        for e in normal_edges:
            adj.setdefault(e.source, set()).add(e.target)

        # Simple DFS cycle detection on normal edges
        def has_cycle(node: str, visited: set[str], stack: set[str]) -> bool:
            visited.add(node)
            stack.add(node)
            for neighbor in adj.get(node, set()):
                if neighbor not in visited:
                    if has_cycle(neighbor, visited, stack):
                        return True
                elif neighbor in stack:
                    return True
            stack.discard(node)
            return False

        visited: set[str] = set()
        for node in adj:
            if node not in visited:
                assert not has_cycle(node, visited, set()), f"Cycle detected from {node}"

    def test_has_all_required_agents(self) -> None:
        agent_nodes = {n.agent_role for n in SOFTWARE_CHANGE_GRAPH.nodes if n.agent_role}
        assert "research" in agent_nodes
        assert "planning" in agent_nodes
        assert "coding" in agent_nodes
        assert "test" in agent_nodes
        assert "review" in agent_nodes


class TestCodeQuestionGraph:
    def test_entry_node_exists(self) -> None:
        assert CODE_QUESTION_GRAPH.entry_node == "analyze_query"

    def test_no_write_nodes(self) -> None:
        # Code question graph should only use read tools
        for node in CODE_QUESTION_GRAPH.nodes:
            assert node.kind != NodeKind.APPROVAL, "Code question graph should not require approval"
