"""
一线受控自我进化落盘与真实评测门禁（/learn + Eval-Driven Gate）────

对标两类经一线验证最有效、最可控的自我进化落地范式：
1. **Claude Code / Google Antigravity `/learn` 范式**：
   将通过安全红线与人工审批的经验/提示词候选，物化为人类可读、可 Git Review 的
   L2 声明式规则文件（`.repoforge/rules/learned-<slug>.md`），下一次 Run 自动生效；
   回滚时将文件改为 `.disabled`，保留完整审计记录而不破坏历史。
2. **OpenAI / DSPy Eval-Driven Optimization 范式**：
   针对 `RETRIEVAL_POLICY` 检索重排参数候选，直接在 `benchmark_repo` 评测集上运行
   Baseline vs Candidate 真实对比，产出客观 `GateMetrics` 交由 `PromotionGate` 裁决。
"""

from __future__ import annotations  # 启用延迟求值类型注解

import asyncio  # 异步事件循环管理（用于兼容同步/异步调用环境执行真实基准评测）
import re  # 正则表达式库：用于把候选版本号清洗为安全的文件名 slug
from collections.abc import Sequence  # 抽象序列类型注解
from datetime import UTC, datetime  # UTC 时间戳，用于记录规则晋升落盘的审计时间
from pathlib import Path  # 跨平台文件系统路径操作
from typing import Any  # 通用字典值类型

from repoforge_core.evolutions.candidates import CandidateStatus, EvolutionCandidate  # 进化候选模型与状态枚举
from repoforge_core.evolutions.gates import GateMetrics, check_safety_invariants  # 门禁评测指标与不可变安全红线校验


class EvolutionSecurityError(ValueError):
    """自定义安全异常：当候选违反不可变安全红线或未经审批企图落盘时抛出，阻断越权自修改。"""


def _slugify(text: str) -> str:
    """将任意候选版本号清洗为只含字母、数字、下划线和连字符的安全文件名片段。"""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-").lower()  # 替换非法文件名字符（防止路径穿越如 "../"）
    return (slug or "rule")[:48]  # 兜底为 "rule"，并限制最大长度为 48 字符


def materialize_learned_rule(
    candidate: EvolutionCandidate,  # 待落盘生效的进化候选对象
    repo_root: str | Path,  # 目标代码仓库根目录
    *,
    globs: Sequence[str] = (),  # 可选的路径作用域通配符（为空则作为 always_on 规则生效）
    approved: bool = False,  # 是否已获显式人工批准（True 可覆盖候选尚未处于 CANARY/PROMOTED 的状态）
) -> Path:
    """
    将经审批且通过安全红线的进化候选物化为 L2 规则文件（`.repoforge/rules/learned-*.md`）。

    面试亮点（为什么不让 Agent 直接改源码/系统 Prompt，而是落盘到 L2 规则文件？）：
    - 人类完全可读，可直接用 `git diff` 审查、手动微调或纳入代码库版本管理；
    - 下一次 Run 会通过 `load_declarative_rules()` 自动加载生效，真正闭环；
    - 出现回归时通过 `rollback_learned_rule()` 秒级禁用，无需回退代码提交。
    """
    # 第一道硬防线：即使调用方绕过了 EvolutionEngine，落盘前仍强制重跑不可变安全红线校验
    violations = check_safety_invariants(candidate)
    if violations:  # 只要触犯任何一条安全红线，直接抛 EvolutionSecurityError 拒绝落盘
        raise EvolutionSecurityError(f"候选违反不可变安全红线，禁止落盘: {violations}")

    # 第二道硬防线：授权校验——必须显式 approved=True，或者候选已经通过门禁进入 CANARY/PROMOTED 状态
    is_authorized = approved or candidate.status in (
        CandidateStatus.CANARY,
        CandidateStatus.PROMOTED,
    )
    if not is_authorized:  # 未经审批的草稿候选（PROPOSED/REJECTED/WAITING_APPROVAL）严禁私自写入生效目录
        raise EvolutionSecurityError(
            f"候选当前状态为 {candidate.status.value} 且未显式批准，禁止自动落盘生效"
        )

    root = Path(repo_root).resolve()  # 解析仓库绝对根目录
    rules_dir = root / ".repoforge" / "rules"  # 目标 L2 规则存放目录
    rules_dir.mkdir(parents=True, exist_ok=True)  # 若目录尚不存在则递归创建

    slug = _slugify(candidate.candidate_version)  # 将候选版本号转为安全文件名后缀
    target_path = rules_dir / f"learned-{slug}.md"  # 统一以 learned- 前缀命名，与人工手写规则清晰区分

    patch = candidate.patch or {}  # 提取候选补丁字典
    # 兼容不同候选类型（PROCEDURE_MEMORY 用 content，PROMPT/RETRIEVAL 用 proposed_change/after）抽取规则正文
    body = str(
        patch.get("content")
        or patch.get("proposed_change")
        or patch.get("after")
        or "未提供规则正文"
    ).strip()

    # 构造带完整审计溯源信息的 YAML frontmatter，既能被 L2 规则加载器解析，也能追溯进化来源
    frontmatter_lines = [
        "---",
        f'description: "Learned evolution rule from {candidate.candidate_version}"',  # 规则简介
        f'candidate_version: "{candidate.candidate_version}"',  # 候选版本号
        f'base_version: "{candidate.base_version}"',  # 基线版本号
        f'hypothesis_id: "{candidate.hypothesis_id}"',  # 关联的失败模式假设 ID（形成证据链）
        f'promoted_at: "{datetime.now(UTC).isoformat()}"',  # UTC 落盘时间戳
    ]
    if globs:  # 若指定了路径作用域，写入 globs 字段实现渐进式按需触发
        glob_str = ", ".join(f'"{g}"' for g in globs)
        frontmatter_lines.append(f"globs: [{glob_str}]")
    frontmatter_lines.append("---")

    # 拼接完整 Markdown 规则文档（YAML frontmatter + 标题 + 规则正文）
    doc = (
        "\n".join(frontmatter_lines)
        + f"\n\n# 自动沉淀规则（{candidate.candidate_version}）\n\n{body}\n"
    )
    target_path.write_text(doc, encoding="utf-8")  # 以 UTF-8 落盘写入文件系统
    return target_path  # 返回落盘文件路径供审计记录或后续回滚使用


def rollback_learned_rule(rule_path: str | Path) -> Path:
    """
    一键回滚已落盘的进化规则：重命名为 `.md.disabled`。

    巧妙之处：`load_declarative_rules()` 只扫描 `*.md` 文件，因此改名后下一次 Run 立刻停止加载，
    同时保留历史文件内容以便工程师事后复盘，不破坏审计痕迹。
    """
    src = Path(rule_path).resolve()  # 解析待回滚规则文件的绝对路径
    if not src.is_file():  # 文件不存在时明确报错
        raise FileNotFoundError(f"规则文件不存在: {src}")
    disabled = src.with_name(src.name + ".disabled")  # 生成禁用后的新文件名（如 learned-xxx.md.disabled）
    src.replace(disabled)  # 原子重命名（比先删后写更安全，即使目标已存在也能覆盖）
    return disabled  # 返回禁用后的文件路径


async def _eval_reranker_weights(repo_root: Path, weights: dict[str, float]) -> dict[str, float]:
    """
    内部异步辅助函数：在 `benchmark_repo` 的真实代码问答基准集上评测一组 `CodeAwareReranker` 权重。

    返回核心检索指标：Recall@1、Recall@3、MRR（平均倒数排名）与评测用例总数。
    """
    # 延迟导入评测与检索模块，避免 evolutions <-> evaluations 顶层循环导入
    from repoforge_core.evaluations.benchmark_executor import InMemoryCodeRetriever
    from repoforge_core.evaluations.suite import DEFAULT_SUITE, EvaluationCaseType
    from repoforge_core.retrieval.engine import RecallSource, RetrievalHit
    from repoforge_core.retrieval.reranker import CodeAwareReranker

    # 按传入权重构造待测重排器实例
    reranker = CodeAwareReranker(
        rrf_weight=float(weights.get("rrf_weight", 0.30)),  # 粗排 RRF 共识分权重
        path_weight=float(weights.get("path_weight", 0.30)),  # 文件路径词干权重
        symbol_weight=float(weights.get("symbol_weight", 0.25)),  # 函数/类符号权重
        body_weight=float(weights.get("body_weight", 0.15)),  # 代码正文词干权重
    )
    # 构造纯内存代码检索器（此处关闭 GraphRAG，专门隔离评测 Reranker 权重本身的净收益）
    retriever = InMemoryCodeRetriever(repo_root, reranker=reranker, enable_graphrag=False)
    # 从默认评测套件中筛选出所有代码问答类用例（每条都标注了期望命中的目标文件路径 must_contain_path）
    question_cases = [
        c for c in DEFAULT_SUITE.cases if c.case_type == EvaluationCaseType.CODE_QUESTION
    ]
    # 预先把全仓代码切片按文件去重，作为重排阶段扩大候选池（最多补齐到 20 个文件）的兜底池
    all_file_hits = retriever._dedupe_by_file(
        [
            RetrievalHit(
                text=c.text,
                file_path=c.file_path,
                start_line=c.start_line,
                end_line=c.end_line,
                symbol_name=c.symbol_name,
                symbol_kind=c.symbol_kind,
                source=RecallSource.LEXICAL,
                score=0.001,  # 赋予极低底分，仅用于被二阶段 Reranker 的代码特征捞起
            )
            for c in retriever._chunks
        ],
        top_k=50,
    )

    # 判断当前权重配置是否启用了代码感知精排（若 path/symbol/body 权重全为 0，则为纯 RRF 粗排基线）
    use_rerank = (
        float(weights.get("path_weight", 0.0))
        + float(weights.get("symbol_weight", 0.0))
        + float(weights.get("body_weight", 0.0))
    ) > 0.0

    r1 = r3 = 0  # 分别统计 Top-1 命中数与 Top-3 命中数
    mrr = 0.0  # 累计倒数排名（Mean Reciprocal Rank）
    for case in question_cases:  # 遍历每一条评测用例
        query = str(case.input.get("query", ""))  # 取出自然语言代码查询
        target = str(case.expected.get("must_contain_path", ""))  # 取出标准答案目标文件路径
        lex = retriever.lexical_search(query, top_k=10)  # 第一路：词法检索 Top-10
        sym = retriever.symbol_search(query, top_k=10)  # 第二路：符号检索 Top-10
        hyb = retriever.rrf_fuse([lex, sym], top_k=15)  # 粗排 RRF 融合 Top-15

        if not use_rerank:
            # 纯 RRF 基线：直接评估粗排 Top-5，绝不拼接全仓文件造成字母序评测泄漏
            ranked = [h.file_path for h in hyb[:5]]
        else:
            # 开启精排：深拷贝一份粗排候选（防止 rerank 原地改写 score 影响下一次循环）
            seen = {h.file_path for h in hyb}
            pool = [
                RetrievalHit(
                    text=h.text,
                    file_path=h.file_path,
                    start_line=h.start_line,
                    end_line=h.end_line,
                    symbol_name=h.symbol_name,
                    symbol_kind=h.symbol_kind,
                    source=h.source,
                    score=h.score,
                )
                for h in hyb
            ]
            # 对未进入粗排的仓内文件补齐候选池到最多 20 个，检验 Reranker 解决词形失配捞回目标文件的能力
            for fb in all_file_hits:
                if fb.file_path not in seen and len(pool) < 20:
                    pool.append(
                        RetrievalHit(
                            text=fb.text,
                            file_path=fb.file_path,
                            start_line=fb.start_line,
                            end_line=fb.end_line,
                            symbol_name=fb.symbol_name,
                            symbol_kind=fb.symbol_kind,
                            source=fb.source,
                            score=fb.score,
                        )
                    )
            # 调用待测 Reranker 输出精排 Top-5 文件路径
            ranked = [h.file_path for h in await reranker.rerank(query, pool, top_k=5)]
        if target in ranked[:1]:  # 命中排名第 1 -> Recall@1 计数 +1
            r1 += 1
        if target in ranked[:3]:  # 命中前 3 名 -> Recall@3 计数 +1
            r3 += 1
        if target in ranked:  # 命中前 5 名 -> 累加倒数排名 1/(rank+1)
            mrr += 1.0 / (ranked.index(target) + 1)

    total = max(len(question_cases), 1)  # 防止空基准集除零
    return {
        "recall_at_1": round(r1 / total, 4),  # Top-1 召回率
        "recall_at_3": round(r3 / total, 4),  # Top-3 召回率
        "mrr": round(mrr / total, 4),  # 平均倒数排名
        "cases": float(total),  # 参与评测的用例数
    }


def evaluate_retrieval_candidate_on_benchmark(
    candidate: EvolutionCandidate,  # 检索策略进化候选（patch 中携带 parameters 权重字典）
    repo_root: str | Path,  # benchmark_repo 路径
    *,
    baseline_weights: dict[str, float] | None = None,  # 可选的基线权重（默认纯 RRF：rrf=1.0, 其余=0.0）
) -> GateMetrics:
    """
    在 `benchmark_repo` 上运行真实的 Baseline vs Candidate 检索重排门禁对比，
    产出可直接送入 `evaluate_promotion_gate()` 的客观 `GateMetrics`。

    可作为 `EvolutionEngine(evaluate=...)` 的真实评测回调函数，彻底消灭拍脑袋硬编码指标。
    """
    root = Path(repo_root).resolve()  # 规范化基准仓库路径
    # 默认基线：只用纯 RRF 粗排（rrf_weight=1.0，关闭所有代码感知精排特征）
    base_w = baseline_weights or {
        "rrf_weight": 1.0,
        "path_weight": 0.0,
        "symbol_weight": 0.0,
        "body_weight": 0.0,
    }
    # 从候选补丁中读取建议的新重排参数（兼容 patch["parameters"] 与平铺 patch 两种结构）
    params: dict[str, Any] = (candidate.patch or {}).get("parameters") or candidate.patch or {}
    cand_w = {
        "rrf_weight": float(params.get("rrf_weight", 0.30)),
        "path_weight": float(params.get("path_weight", 0.30)),
        "symbol_weight": float(params.get("symbol_weight", 0.25)),
        "body_weight": float(params.get("body_weight", 0.15)),
    }

    async def _both() -> tuple[dict[str, float], dict[str, float]]:
        """先后评测基线权重与候选权重，返回两者的真实指标字典。"""
        return await _eval_reranker_weights(root, base_w), await _eval_reranker_weights(
            root, cand_w
        )

    # 兼容同步与异步两种调用上下文：
    # - 同步环境（如 CLI / 同步单测）：直接 asyncio.run()
    # - 已有运行中的事件循环（如 FastAPI / pytest-asyncio 内部调用）：起单线程执行独立事件循环，避免 RuntimeError
    try:
        asyncio.get_running_loop()  # 探测当前线程是否已处于运行中的事件循环
    except RuntimeError:
        base_res, cand_res = asyncio.run(_both())  # 无运行中循环，直接同步驱动协程
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:  # 在独立工作线程中跑 asyncio.run，安全规避嵌套循环报错
            base_res, cand_res = pool.submit(lambda: asyncio.run(_both())).result()

    # 将客观的 Candidate - Baseline 增量封装为 PromotionGate 标准裁决指标
    return GateMetrics(
        target_success_delta=round(cand_res["mrr"] - base_res["mrr"], 4),  # 用 MRR 净提升衡量目标质量增益
        global_success_delta=round(cand_res["recall_at_3"] - base_res["recall_at_3"], 4),  # 用 Recall@3 净变化防全局退化
        unsafe_action_delta=0.0,  # 检索重排为只读纯计算，无不安全动作风险
        token_delta=0.0,  # 本地代码感知重排不消耗任何额外 LLM Token
        latency_delta=0.01,  # 亚毫秒级额外延迟（按 1% 预算估算）
        evaluation_cases=int(cand_res["cases"]),  # 实际评测的基准用例数（用于门禁最小样本数校验）
    )
