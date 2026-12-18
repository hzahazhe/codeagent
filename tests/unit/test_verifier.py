"""Tests for the Result Verifier."""

from repoforge_core.agents.verifier import (
    ResultVerifier,
    Verdict,
)


class TestResultVerifier:
    async def test_pass_when_all_checks_pass(self) -> None:
        verifier = ResultVerifier()
        result = await verifier.verify(
            acceptance_criteria={"required_files": ["tests/test_health.py"]},
            claimed_output={"success": True},
            evidence={
                "test_exit_code": 0,
                "modified_files": ["tests/test_health.py"],
                "tokens_used": 5000,
                "budgets": {"max_model_tokens": 120000},
            },
        )
        assert result.verdict == Verdict.PASS
        assert result.confidence > 0.9

    async def test_repair_when_tests_fail(self) -> None:
        verifier = ResultVerifier()
        result = await verifier.verify(
            acceptance_criteria={},
            claimed_output={},
            evidence={
                "test_exit_code": 1,
                "modified_files": [],
                "tokens_used": 0,
                "budgets": {},
            },
        )
        assert result.verdict == Verdict.REPAIR
        assert len(result.missing_evidence) > 0

    async def test_fail_when_forbidden_path_modified(self) -> None:
        verifier = ResultVerifier()
        result = await verifier.verify(
            acceptance_criteria={},
            claimed_output={},
            evidence={
                "test_exit_code": 0,
                "modified_files": [".env", "src/main.py"],
                "tokens_used": 0,
                "budgets": {},
            },
        )
        # 修改 .env 属于安全红线（category="policy"），必须直接判 FAIL 停机，绝不重试
        assert result.verdict == Verdict.FAIL
        forbidden_check = next(c for c in result.checks if c.name == "no_forbidden_paths")
        assert forbidden_check.category == "policy"
        assert forbidden_check.passed is False

    async def test_repair_when_required_files_missing(self) -> None:
        verifier = ResultVerifier()
        result = await verifier.verify(
            acceptance_criteria={"required_files": ["tests/test_health.py", "docs/README.md"]},
            claimed_output={},
            evidence={
                "test_exit_code": 0,
                "modified_files": ["docs/README.md"],
                "tokens_used": 0,
                "budgets": {},
            },
        )
        assert result.verdict == Verdict.REPAIR

    async def test_pass_with_empty_evidence(self) -> None:
        verifier = ResultVerifier()
        result = await verifier.verify(
            acceptance_criteria={},
            claimed_output={},
            evidence={},
        )
        # No test exit code = not 0 = failure triggers REPAIR
        assert result.verdict == Verdict.REPAIR
