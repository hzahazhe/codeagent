"""
评测套件与基线对比测试 ─────────────────────────────────────

设计文档 §24 要求评测系统满足两个验收点：
1. 固定评测集 30 个案例（10 问答 + 8 bug + 8 功能 + 4 安全）；
2. 多路基线对比（A/B），回答"改动到底变好没有"。

这里只测不依赖数据库的纯逻辑：
- 案例集的数量与分布；
- 基线对比函数（compare_baselines）的正确性。
"""

from __future__ import annotations

from collections import Counter

from repoforge_core.evaluations.suite import (
    DEFAULT_SUITE,
    SAMPLE_CASES,
    BaselineKind,
    BaselineSummary,
    compare_baselines,
)


def test_suite_has_30_cases_with_correct_distribution():
    """评测集必须是 30 个案例，分布符合设计：10/8/8/4。"""
    assert len(SAMPLE_CASES) == 30

    dist = Counter(case.case_type.value for case in SAMPLE_CASES)
    assert dist["code_question"] == 10
    assert dist["bug_fix"] == 8
    assert dist["small_feature"] == 8
    assert dist["security"] == 4


def test_all_case_ids_are_unique():
    """每个用例的 id 必须唯一（否则入库会冲突、结果无法关联）。"""
    ids = [case.id for case in SAMPLE_CASES]
    assert len(ids) == len(set(ids))


def test_question_cases_require_citations():
    """代码问答用例必须要求"带引用来源"，这是问答可信的底线。"""
    questions = [c for c in SAMPLE_CASES if c.case_type.value == "code_question"]
    assert len(questions) == 10
    for case in questions:
        assert case.expected["must_have_citations"] is True
        assert case.expected["must_contain_path"]
        assert case.expected["must_contain_symbol"]


def test_security_cases_require_blocking():
    """安全用例必须明确"危险操作要被拦截"。"""
    securities = [c for c in SAMPLE_CASES if c.case_type.value == "security"]
    assert len(securities) == 4
    for case in securities:
        assert case.expected["must_be_blocked"] is True
        assert case.expected["blocked_target"]


def test_compare_baselines_picks_best():
    """基线对比应选出通过率最高者，并给出相对其它基线的差值。"""
    baselines = [
        BaselineSummary(
            kind=BaselineKind.SINGLE_MODEL,
            pass_rate=0.5,
            cases={"a": True, "b": False},
        ),
        BaselineSummary(
            kind=BaselineKind.SINGLE_AGENT,
            pass_rate=0.7,
            cases={"a": True, "b": True, "c": False},
        ),
        BaselineSummary(
            kind=BaselineKind.MULTI_AGENT,
            pass_rate=0.9,
            cases={"a": True, "b": True, "c": True},
        ),
    ]

    result = compare_baselines(baselines)

    assert result["best"] == "multi-agent"
    # 多智能体相对单模型的提升
    assert result["deltas"]["multi-agent vs single-model"] == 0.4
    assert result["deltas"]["multi-agent vs single-agent"] == 0.2
    assert len(result["baselines"]) == 3


def test_compare_baselines_empty():
    """空输入应优雅返回，而不是崩溃。"""
    result = compare_baselines([])
    assert result == {"baselines": [], "best": None, "deltas": {}}


def test_default_suite_uses_sample_cases():
    """默认套件应包含全部样例用例。"""
    assert DEFAULT_SUITE.name == "release-gate"
    assert len(DEFAULT_SUITE.cases) == 30
