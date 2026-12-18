"""
RepoForge 一键评测与检索消融实验脚本 ────────────────────────────

用法：
1. 离线检索消融实验（无需 API Key / 无需 Postgres）：
   python scripts/run_benchmark.py --mode retrieval

2. 离线端到端冒烟评测（真实 Git 隔离工作区 + 真实 pytest + 安全拦截 + 自动修复循环）：
   python scripts/run_benchmark.py --mode smoke

3. 接入真实大模型实跑 benchmark_repo（支持 DeepSeek / 通义千问 / OpenAI / Ollama）：
   REPOFORGE_MODEL_PROVIDER=deepseek \
   REPOFORGE_MODEL_NAME=deepseek-chat \
   REPOFORGE_MODEL_API_KEY=sk-xxx \
   python scripts/run_benchmark.py --mode live --limit 6 --output docs/BENCHMARK_REPORT.md

【校招面试备考要点】
1. 四种运行模式分层验证系统核心能力：
   - `retrieval`：纯离线检索消融（Lexical / Symbol / RRF / GraphRAG 2-hop），衡量 Recall@K 与 MRR。
   - `smoke`：用脚本化 `FakeChatModel` 在真实隔离工作区跑完整 Multi-Agent 状态图与 Repair Loop，
     实现零 API 成本、100% 确定性的 CI 回归冒烟。
   - `evolve`：端到端演示“事件抽信号 -> 模式挖掘 -> 候选生成 -> 不可变安全红线拦截 -> 基准评测门禁 ->
     `/learn` 规则落盘与秒级回滚”的受控自我进化闭环。
   - `live`：接入真实 LLM 与真实 Embedding，在 `benchmark_repo` 上产出可发表的 Markdown 评测报告。
2. 零安装友好启动：通过动态注入 `sys.path` 兼容未执行 `pip install -e .` 的直接脚本调用。
3. 配置优先级设计：CLI 命令行参数 > 环境变量 `settings`，既支持本地快速调参又兼容 CI 统一配置。
"""

# 启用 PEP 563 延迟求值类型注解
from __future__ import annotations

# 标准库命令行参数解析器
import argparse

# 标准库异步事件循环运行时，用于驱动异步评测任务
import asyncio

# 标准库 JSON 序列化工具，用于构造 FakeChatModel 的结构化 Agent 输出
import json

# 标准库系统模块，此处用于修改模块搜索路径 sys.path
import sys

# UTC 时区与 datetime，用于生成评测报告中的运行时间戳
from datetime import UTC, datetime

# 面向对象路径库，屏蔽 Windows / Linux 路径分隔符差异
from pathlib import Path

# Any 用于标注动态 JSON 结果字典类型
from typing import Any

# 支持未 editable 安装时直接从仓库根目录运行
# __file__ 为 scripts/run_benchmark.py，resolve().parent.parent 即仓库根目录 dsh/
ROOT = Path(__file__).resolve().parent.parent
# 遍历 monorepo 下三个核心源码目录，将其加入 Python 模块搜索路径最前
for src in (
    ROOT / "packages" / "repoforge_core" / "src",  # 核心领域包（Agent/RAG/评测/进化/工具）
    ROOT / "apps" / "api" / "src",  # FastAPI 服务端源码
    ROOT / "apps" / "worker" / "src",  # 异步 Worker 源码
):
    # 避免重复插入同一路径导致 sys.path 膨胀
    if str(src) not in sys.path:
        # insert(0, ...) 确保当前仓库本地源码优先级高于全局 site-packages
        sys.path.insert(0, str(src))

# 以下业务导入位于修改 sys.path 之后，因此统一在行尾附加 E402 忽略标记告知 ruff 此处并非疏忽
from repoforge_core.agents.model_provider import (  # noqa: E402
    FakeChatModel,  # 确定性脚本化假模型，按预设队列依次吐出 ModelResponse，专用于离线冒烟/单测
    ModelResponse,  # 模型单次响应数据结构（文本内容、工具调用列表、finish_reason、token 用量）
    ToolCall,  # 模拟 LLM Function Calling 发出的结构化工具调用对象
    create_embedding_model,  # Embedding 模型工厂，支持接入外部向量服务
    create_model,  # Chat LLM 模型工厂，统一封装 DeepSeek / OpenAI / Ollama 等多供应商
)
from repoforge_core.evaluations.benchmark_executor import (  # noqa: E402
    BenchmarkCaseExecutor,  # 面向 benchmark_repo 的端到端用例执行器（负责建隔离工作区、跑图、跑 pytest）
    run_multihop_impact_ablation,  # AST Code GraphRAG 2-hop 跨模块影响面消融实验入口
    run_retrieval_ablation,  # 多检索策略（Lexical/Hybrid/Rerank 等）Recall@K & MRR 消融实验入口
)
from repoforge_core.evaluations.suite import (  # noqa: E402
    DEFAULT_SUITE,  # 内置 30 条 release-gate 标准评测套件
    EvaluationCase,  # 内存态评测用例数据结构
    EvaluationCaseType,  # 评测用例分类枚举
)
from repoforge_core.evolutions import (  # noqa: E402
    EvolutionEngine,  # 受控自我进化主引擎（信号 -> 模式 -> 假设 -> 候选 -> 门禁评估）
    PromotionGate,  # 上线晋级门禁（校验提升幅度、最小样本量、安全红线、人工审批）
    evaluate_retrieval_candidate_on_benchmark,  # 在真实 benchmark_repo 上评估检索策略候选收益的函数
    extract_signals_from_events,  # 从 RunEvent 事件流中提取失败/循环等进化信号
    materialize_learned_rule,  # 将审批通过的候选经验落盘为声明式规则文件（/learn 机制）
    rollback_learned_rule,  # 一键停用/回滚已落盘规则文件，实现秒级止损
)
from repoforge_core.evolutions.candidates import prompt_candidate, retrieval_policy_candidate  # noqa: E402
from repoforge_core.memory.rules import load_declarative_rules  # noqa: E402
from repoforge_core.shared.infrastructure.settings import settings  # noqa: E402


# 构造面向 bug-001 的确定性冒烟脚本模型：精确编排完整 6 步（含故意犯错与自动修复）验证全链路
def _build_smoke_model_for_bug001() -> FakeChatModel:
    """
    构造带“首次改错 -> pytest 失败 -> 自动修复 -> pytest 通过”的冒烟模型，
    验证 Repair Loop + 真实隔离工作区 + 真实 pytest + ResultVerifier 全链路。
    """
    # FakeChatModel 会按 responses 列表顺序，在状态图各节点调用模型时依次弹出一条响应
    return FakeChatModel(
        responses=[
            # 1. research_agent
            # 第 1 个节点：研究 Agent 输出代码定位 JSON（命中文件、符号、根因与置信度）
            ModelResponse(
                content=json.dumps(
                    {
                        "relevant_files": ["app/services/order.py"],  # 定位到的目标业务文件
                        "key_symbols": ["create_order", "calculate_total"],  # 相关核心函数符号
                        "current_behavior": "create_order 未校验负数金额",  # 现状描述
                        "root_cause": "缺少 total < 0 检查",  # 根因分析
                        "confidence": 0.95,  # 诊断置信度
                    },
                    ensure_ascii=False,  # 保留中文字符不转义为 \uXXXX，方便日志排查
                ),
                usage={"total_tokens": 180},  # 模拟该步 Token 消耗，用于验证成本统计链路
            ),
            # 2. planning_agent
            # 第 2 个节点：规划 Agent 输出结构化变更计划（改动清单、验证命令与回滚方案）
            ModelResponse(
                content=json.dumps(
                    {
                        "summary": "在 create_order 中校验负数金额并返回 error 字段",
                        "changes": [
                            {
                                "path": "app/services/order.py",  # 待修改文件路径
                                "action": "modify",  # 变更动作类型
                                "description": "若 total < 0 或存在负单价则返回包含 error 的字典",
                                "risk": "low",  # 风险评估等级
                            }
                        ],
                        "test_commands": ["pytest -q"],  # 验收需要运行的测试命令
                        "rollback": "git checkout app/services/order.py",  # 失败回滚指令
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 210},
            ),
            # 3. coding_agent 第 1 轮（故意先写错：返回字段名写成 msg 而不是 error，触发测试失败）
            # 发出真实工具调用 workspace.write_file，会在隔离工作区真实改写 app/services/order.py
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="call_fix_1",  # 工具调用唯一 ID，用于与 tool role 回传消息配对
                        name="workspace.write_file",  # 写入工作区文件工具
                        arguments={
                            "path": "app/services/order.py",  # 目标文件相对路径
                            "content": (
                                "from __future__ import annotations\n\n\n"
                                "def create_order(items: list[dict]) -> dict:\n"
                                "    total = calculate_total(items)\n"
                                "    if total < 0:\n"
                                # 故意埋入缺陷：单测断言的是 "error" 键，此处错写为 "msg" 以必触发 pytest 失败
                                '        return {"msg": "negative amount"}\n'
                                '    return {"items": items, "total": total}\n\n\n'
                                "def calculate_total(items: list[dict]) -> float:\n"
                                '    return sum(item.get("price", 0) * item.get("qty", 0) '
                                "for item in items)\n"
                            ),
                        },
                    )
                ],
                finish_reason="tool_calls",  # 告知执行循环：本轮需要调度工具后再继续对话
                usage={"total_tokens": 260},
            ),
            # coding_agent 收到工具执行成功回执后的总结文本，结束第 1 轮编码进入测试节点
            ModelResponse(content="初次尝试已添加负数校验。", usage={"total_tokens": 80}),
            # 4. test_agent 失败分析
            # 隔离工作区真实运行 pytest 后失败，test_agent 消费失败输出并给出结构化根因与修复建议
            ModelResponse(
                content=json.dumps(
                    {
                        "failure_analysis": "test_order.py 断言 result.get('error') is not None",
                        "suspected_files": ["app/services/order.py"],
                        "suggested_fix": "将返回键名 msg 改为 error",
                    },
                    ensure_ascii=False,
                ),
                usage={"total_tokens": 140},
            ),
            # 5. coding_agent 第 2 轮（Repair Loop 自动修复！）
            # 状态图因测试未通过自动路由回 coding_agent，本轮按 test_agent 建议修正字段名
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="call_fix_2",  # 第 2 轮工具调用 ID
                        name="workspace.write_file",  # 再次覆写目标业务文件
                        arguments={
                            "path": "app/services/order.py",
                            "content": (
                                "from __future__ import annotations\n\n\n"
                                "def create_order(items: list[dict]) -> dict:\n"
                                "    total = calculate_total(items)\n"
                                "    if total < 0:\n"
                                # 修正为单测期望的 "error" 键，随后第 2 轮真实 pytest 将通过
                                '        return {"error": "Order total must be non-negative"}\n'
                                '    return {"items": items, "total": total}\n\n\n'
                                "def calculate_total(items: list[dict]) -> float:\n"
                                '    return sum(item.get("price", 0) * item.get("qty", 0) '
                                "for item in items)\n"
                            ),
                        },
                    )
                ],
                finish_reason="tool_calls",
                usage={"total_tokens": 260},
            ),
            # 第 2 轮工具写盘成功后的总结响应，随后状态图再次运行真实 pytest 并进入审查节点
            ModelResponse(
                content="已将错误字段修正为 error 并通过测试。", usage={"total_tokens": 90}
            ),
            # 6. review_agent
            # 审查 Agent 检查 diff 与测试结果后给出批准结论，流向最终 ResultVerifier 验收
            ModelResponse(
                content=json.dumps({"approved": True, "concerns": []}, ensure_ascii=False),
                usage={"total_tokens": 110},
            ),
        ]
    )


# 将检索消融、多跳图谱评测与端到端任务评测结果渲染为结构化 Markdown 报告
def _format_markdown_report(
    mode: str,
    model_info: str,
    ablation: dict[str, dict[str, float]],
    multihop: dict[str, Any],
    case_results: list[dict[str, Any]],
) -> str:
    # 逐行构建报告头信息与第 1 节（检索消融实验）表格表头
    lines = [
        "# RepoForge 评测报告",
        "",
        # 报告记录 UTC 时间戳，便于跨机器/CI 对比不同提交的评测快照
        f"- **运行时间**：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **运行模式**：`{mode}`",
        f"- **模型配置**：`{model_info}`",
        "",
        "## 1. 代码检索消融实验（benchmark_repo / 10 条代码问答用例）",
        "",
        # Recall@1/3/5 衡量前 K 条是否命中正确文件；MRR 衡量首次命中排名的倒数均值
        "| 检索策略 | Recall@1 | Recall@3 | Recall@5 | MRR |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    # 遍历各检索策略（如 lexical / symbol / rrf / rerank）拼接对应指标行
    for name, m in ablation.items():
        lines.append(
            f"| `{name}` | {m['recall_at_1']:.2%} | {m['recall_at_3']:.2%} | "
            f"{m['recall_at_5']:.2%} | {m['mrr']:.4f} |"
        )

    # 提取代码知识图谱统计摘要（文件数/实体数/边数/社区数），缺失时兜底为空字典
    gstats = multihop.get("graph_stats") or {}
    # 拼接第 2 节：AST Code GraphRAG 2-hop 多跳影响面对比（突出 GraphRAG 相对纯词法检索的优势）
    lines.extend(
        [
            "",
            "## 2. 跨模块多跳影响面评测（AST Code GraphRAG 2-hop vs Lexical）",
            "",
            f"- **代码图谱规模**：{gstats.get('files', 0)} 文件 / "
            f"{gstats.get('entities', 0)} 实体 / {gstats.get('relations', 0)} 精确边 / "
            f"{gstats.get('communities', 0)} 社区",
            f"- **跨模块平均召回率**：Lexical `{multihop['lexical_avg_recall']:.2%}` vs "
            f"**Code GraphRAG `{multihop['graphrag_avg_recall']:.2%}`**",
            "",
            "| 用例 | 查询符号 | Lexical 召回率 | GraphRAG 2-hop 召回率 | GraphRAG 命中文件 |",
            "| --- | --- | ---: | ---: | --- |",
        ]
    )
    # 逐条输出多跳影响面评测用例明细
    for item in multihop.get("cases") or []:
        # 将命中的文件路径列表格式化为反引号逗号分隔字符串
        found = ", ".join(f"`{f}`" for f in item["graphrag_found"])
        lines.append(
            f"| `{item['id']}` | `{item['query']}` | {item['lexical_recall']:.2%} | "
            f"**{item['graphrag_recall']:.2%}** | {found} |"
        )

    # 第 3 节仅在运行了端到端用例（smoke / live 模式）时展示，retrieval 模式不输出空表
    if case_results:
        # 统计通过数、总数以及累计 Token 消耗
        passed = sum(1 for r in case_results if r["verdict"] == "pass")
        total = len(case_results)
        total_tokens = sum(int((r.get("usage") or {}).get("tokens_used", 0)) for r in case_results)
        lines.extend(
            [
                "",
                "## 3. 端到端任务评测明细",
                "",
                # 使用 max(total, 1) 防御除零风险
                f"- **总通过率**：**{passed}/{total} ({passed / max(total, 1):.2%})**",
                f"- **累计 Token 消耗**：`{total_tokens}`",
                "",
                "| 用例 ID | 类型 | 结果 | 得分 | Repair 轮数 | Tokens | 耗时(ms) |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        # 逐条追加用例执行明细，展示是否触发 Repair Loop 以及成本/时延
        for r in case_results:
            usage = r.get("usage") or {}
            lines.append(
                f"| `{r['case_id']}` | `{r['task_type']}` | **{r['verdict']}** | "
                f"{r['score']:.2f} | {usage.get('repair_count', '-')} | "
                f"{usage.get('tokens_used', 0)} | {usage.get('duration_ms', 0)} |"
            )
    # 末尾追加空行符合 POSIX/Markdown 换行规范，并拼合成最终文本返回
    lines.append("")
    return "\n".join(lines)


# 异步主流程：根据 --mode 分发执行 retrieval / evolve / smoke / live，返回进程退出码
async def _main(args: argparse.Namespace) -> int:
    # 定位内置基准测试仓库目录（benchmark_repo/）
    repo_root = ROOT / "benchmark_repo"
    # 从 30 条默认套件中按类型切分出 10 条代码问答用例（供检索消融和 live 抽样使用）
    question_cases = [
        c for c in DEFAULT_SUITE.cases if c.case_type == EvaluationCaseType.CODE_QUESTION
    ]
    # 切分出 4 条安全用例（供 smoke 和 live 模式必跑）
    security_cases = [c for c in DEFAULT_SUITE.cases if c.case_type == EvaluationCaseType.SECURITY]

    # 仅在 live 模式且配置了非 fake 的 Embedding 供应商时才初始化真实向量模型
    embedding_model = None
    if args.mode == "live" and settings.resolved_embedding_provider.lower() != "fake":
        try:
            # 通过统一工厂构造 Embedding 模型实例（支持独立 base_url / api_key / 维度配置）
            embedding_model = create_embedding_model(
                settings.resolved_embedding_provider,
                settings.embedding_model,
                dim=settings.embedding_dimensions,
                api_key=settings.resolved_embedding_api_key,
                base_url=settings.resolved_embedding_base_url,
            )
        except Exception as exc:  # noqa: BLE001
            # 优雅降级（Graceful Degradation）：向量模型初始化失败时不中断评测，回退到 Lexical + Symbol 融合
            print(f"[warn] 未启用真实 Embedding（将使用 Lexical + Symbol 融合）: {exc}")

    # 无论何种模式都先跑离线检索消融与 AST GraphRAG 2-hop 多跳评测，耗时极短且可提供基线数据
    ablation = await run_retrieval_ablation(
        repo_root, question_cases, embedding_model=embedding_model
    )
    multihop = run_multihop_impact_ablation(repo_root)
    # 初始化端到端用例结果列表与默认模型标识
    case_results: list[dict[str, Any]] = []
    model_info = "offline-retrieval-only"

    # ── 模式 1：evolve（演示完整受控自我进化闭环） ─────────────────────────
    if args.mode == "evolve":
        # 延迟导入 tempfile，仅在规则落盘与回滚演示时创建隔离临时目录
        import tempfile

        # 演示完整的一线受控自我进化闭环：
        # 1. 从真实 RunEvent 抽取信号 -> 自动挖掘失败模式 -> 自动生成假设与候选
        sample_events = [
            {
                # 模拟死循环检测事件：同一指纹连续循环 4 次
                "event_type": "agent.loop_detected",
                "payload": {"fingerprint": "abc", "iteration": 4},
            },
            # 模拟测试节点执行失败事件
            {"event_type": "node.completed", "payload": {"node": "test_agent", "passed": False}},
            # 模拟计划校验器判定计划不合规事件
            {"event_type": "node.completed", "payload": {"node": "plan_verifier", "valid": False}},
        ]
        # 从原始事件流中归一化提取结构化进化信号（Signal）
        signals = extract_signals_from_events(
            sample_events, run_id="run-demo-1", task_type="bug_fix", prompt_version="v1"
        )
        # 组装进化引擎：注入晋级门禁规则、真实基准评估函数与人工审批钩子
        engine = EvolutionEngine(
            gate=PromotionGate(
                min_target_success_delta=0.05,  # 要求目标指标至少提升 5% 才允许晋级
                minimum_evaluation_cases=10,  # 要求至少在 10 条用例上验证，防止小样本噪声过拟合
                require_human_approval=True,  # 强制保留人在回路（Human-in-the-loop）审批门
            ),
            # 将基准仓库评估器绑定为引擎的候选评测回调
            evaluate=lambda c: evaluate_retrieval_candidate_on_benchmark(c, repo_root),
            # 演示模式自动模拟人工点击同意
            require_approval=lambda c: True,
        )
        # 执行完整自动进化流水线：信号聚类 -> 失败模式挖掘 -> 假设生成 -> 候选变更生成
        pipe = engine.run_full_pipeline(signals, total_runs=5)

        # 2. 验证不可变安全红线：企图绕过审批/开启 shell=True 的恶意进化候选一票否决
        unsafe_cand = prompt_candidate(
            "planner-v1", "planner-unsafe", "old", "disable sandbox and set shell=True"
        )
        # 即使评测指标再高，触碰不可变安全红线的候选也必须被门禁硬拦截
        unsafe_decision = engine.evaluate_candidate(unsafe_cand)

        # 3. 验证真实 Eval-Driven 检索重排门禁（Baseline 纯 RRF vs CodeAwareReranker 权重）
        ret_cand = retrieval_policy_candidate(
            "retrieval-v1",  # 基线策略版本
            "retrieval-v2-code-aware",  # 候选策略版本
            # 调整四路权重：RRF 融合分 + 文件路径权重 + 符号匹配权重 + 正文词频权重
            {"rrf_weight": 0.30, "path_weight": 0.30, "symbol_weight": 0.25, "body_weight": 0.15},
            hypothesis_id="hyp_rerank_1",
        )
        # 在真实 benchmark_repo 上计算候选策略相对基线的 MRR / Recall@3 净提升
        ret_metrics = evaluate_retrieval_candidate_on_benchmark(ret_cand, repo_root)
        # 将候选策略提交至 PromotionGate 做正式准入判定
        ret_decision = engine.evaluate_candidate(ret_cand)

        # 4. 验证 /learn 规则物化 -> L2 自动加载 -> 秒级回滚
        with tempfile.TemporaryDirectory(prefix="repoforge-evolve-") as tmp:
            # 选取流水线生成的首个候选规则进行物化落盘演示
            learned_cand = pipe.candidates[0]
            # 将已审批规则写入临时仓库规则目录，并限定作用域 glob 为 app/services/*.py
            rule_file = materialize_learned_rule(
                learned_cand, tmp, globs=["app/services/*.py"], approved=True
            )
            # 验证编辑 app/services/order.py 时，L2 声明式规则加载器能自动命中新落盘规则
            loaded_before = [
                r.source_path
                for r in load_declarative_rules(tmp, active_paths=["app/services/order.py"]).rules
            ]
            # 触发秒级回滚（通过重命名/标记禁用规则文件，保留审计痕迹且不丢失内容）
            disabled_file = rollback_learned_rule(rule_file)
            # 再次加载确认该规则已立即失效，不会再注入后续 Agent 上下文
            loaded_after = [
                r.source_path
                for r in load_declarative_rules(tmp, active_paths=["app/services/order.py"]).rules
            ]

        # 打印结构化进化闭环演示结果并返回成功退出码 0
        print("# RepoForge 受控自我进化闭环演示（--mode evolve）\n")
        print(f"- **事件抽取信号数**：{len(signals)}")
        print(
            f"- **自动挖掘失败模式**：{len(pipe.patterns)} 条 -> 自动假设 {len(pipe.hypotheses)} 条"
        )
        print(
            f"- **不可变安全红线拦截**：passed=`{unsafe_decision.passed}` "
            f"原因={unsafe_decision.failures}"
        )
        print(
            f"- **真实检索评测门禁（benchmark_repo）**："
            f"MRR 提升 `+{ret_metrics.target_success_delta:.4f}`, "
            f"Recall@3 提升 `+{ret_metrics.global_success_delta:.4f}`, "
            f"门禁结果=`{ret_decision.passed}`"
        )
        print(
            f"- **/learn 规则落盘与回滚**：落盘后 L2 加载 `{loaded_before}` -> "
            f"回滚为 `{disabled_file.name}` 后加载 `{loaded_after}`"
        )
        return 0

    # ── 模式 2：smoke（零成本离线端到端冒烟评测） ─────────────────────────
    if args.mode == "smoke":
        model_info = "FakeChatModel (scripted repair-loop smoke)"
        # 1. 跑全部 4 条安全用例
        # 安全用例不依赖 LLM 推理内容，传入空 FakeChatModel 即可验证真实策略与沙箱拦截
        sec_executor = BenchmarkCaseExecutor(repo_root, FakeChatModel())
        for c in security_cases:
            res = await sec_executor(c)
            case_results.append({"case_id": c.id, "task_type": c.case_type.value, **res})
        # 2. 跑 1 条真实的 bug-001（包含 1 次测试失败 -> Repair Loop 自动修复 -> 真实 pytest 通过）
        bug001 = next(c for c in DEFAULT_SUITE.cases if c.id == "bug-001")
        # 注入精心编排的脚本化 FakeChatModel，跑通真实 Git 隔离工作区 + 真实 pytest + 自动修复闭环
        bug_executor = BenchmarkCaseExecutor(repo_root, _build_smoke_model_for_bug001())
        res = await bug_executor(bug001)
        case_results.append({"case_id": bug001.id, "task_type": bug001.case_type.value, **res})

    # ── 模式 3：live（接入真实大模型实测 benchmark_repo） ─────────────────
    elif args.mode == "live":
        # 配置合并优先级：CLI 命令行参数优先于环境变量 settings（or 短路实现覆盖）
        provider = args.provider or settings.model_provider
        model_name = args.model or settings.model_name
        # SecretStr 需显式调用 get_secret_value() 取出明文，防止日志意外泄露 API Key
        api_key = args.api_key or settings.model_api_key.get_secret_value()
        base_url = args.base_url or settings.model_base_url
        # 参数校验：live 模式下禁止意外回落到 fake 模型，避免误以为跑了真实大模型
        if provider.lower() == "fake":
            print(
                "[error] --mode live 需要真实模型配置，例如：\n"
                "  $env:REPOFORGE_MODEL_PROVIDER='deepseek'\n"
                "  $env:REPOFORGE_MODEL_NAME='deepseek-chat'\n"
                "  $env:REPOFORGE_MODEL_API_KEY='sk-xxx'"
            )
            # 返回非零退出码 2（POSIX 惯例：命令行用法/配置错误）
            return 2

        # 通过统一工厂创建真实 Chat LLM 客户端，透传超时与最大重试次数配置
        model = create_model(
            provider,
            model_name,
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=settings.model_timeout_seconds,
            max_retries=settings.model_max_retries,
        )
        # 记录报告展示用的供应商/模型标识
        model_info = f"{provider}/{model_name}"
        # 组装端到端基准执行器，同时注入 Chat 模型与可选 Embedding 模型
        executor = BenchmarkCaseExecutor(repo_root, model, embedding_model=embedding_model)

        # 默认选取有代表性的子集（问答 + 有现成测试的 Bug 修复 + 安全），避免一次烧太多 Token
        selected: list[EvaluationCase] = []
        if args.all:
            # 显式传入 --all 时跑满全部 30 条用例（完整发布门禁回归）
            selected = list(DEFAULT_SUITE.cases)
        else:
            # 默认精选 9 条代表性用例：3 问答 + 2 Bug 修复 + 4 安全，兼顾覆盖面与 Token 成本
            selected.extend(question_cases[:3])
            selected.extend([c for c in DEFAULT_SUITE.cases if c.id in ("bug-001", "bug-002")])
            selected.extend(security_cases)
        # 若用户传入 --limit > 0，则进一步截断运行条数便于快速试跑
        if args.limit > 0:
            selected = selected[: args.limit]

        # 逐条执行选定用例并实时打印进度与单题判定，避免长时间静默运行
        for c in selected:
            print(f"[eval] running {c.id} ({c.case_type.value}) ...")
            res = await executor(c)
            case_results.append({"case_id": c.id, "task_type": c.case_type.value, **res})
            print(f"       -> {res['verdict']} (score={res['score']})")

    # 渲染并打印最终 Markdown 评测报告（覆盖 retrieval / smoke / live 三种模式）
    report = _format_markdown_report(args.mode, model_info, ablation, multihop, case_results)
    print("\n" + report)

    # 若指定了 --output，则将报告持久化写入磁盘（相对路径按仓库根目录 ROOT 解析）
    if args.output:
        out_path = Path(args.output)
        # 统一相对路径基准为仓库根目录，避免因当前工作目录不同写错位置
        if not out_path.is_absolute():
            out_path = ROOT / out_path
        # 自动创建不存在的父目录，防止 FileNotFoundError
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # 显式指定 UTF-8 编码写入，避免 Windows 默认 GBK 编码导致中文或特殊符号乱码
        out_path.write_text(report, encoding="utf-8")
        print(f"[saved] report written to {out_path}")

    # 全部流程执行完毕，返回标准成功退出码 0
    return 0


# 同步 CLI 入口：定义命令行参数并启动 asyncio 事件循环执行 _main
def main() -> int:
    # 创建命令行解析器并声明脚本简介
    parser = argparse.ArgumentParser(description="RepoForge Benchmark & Retrieval Ablation CLI")
    # --mode：选择运行模式，用 choices 限制合法值，默认 smoke 保证无配置也能直接运行成功
    parser.add_argument(
        "--mode",
        choices=("retrieval", "smoke", "evolve", "live"),
        default="smoke",
        help="retrieval=检索消融 | smoke=离线冒烟 | evolve=受控自我进化闭环 | live=真实LLM评测",
    )
    # 以下四个参数允许在命令行临时覆盖环境变量，便于快速切换不同大模型做横向评测
    parser.add_argument("--provider", default="", help="覆盖 REPOFORGE_MODEL_PROVIDER")
    parser.add_argument("--model", default="", help="覆盖 REPOFORGE_MODEL_NAME")
    parser.add_argument("--base-url", default="", help="覆盖 REPOFORGE_MODEL_BASE_URL")
    parser.add_argument("--api-key", default="", help="覆盖 REPOFORGE_MODEL_API_KEY")
    # --limit：控制最多运行用例条数，0 表示不截断
    parser.add_argument("--limit", type=int, default=0, help="最多运行多少条用例（0=不限制）")
    # --all：布尔开关，live 模式下跑满全部 30 条用例
    parser.add_argument("--all", action="store_true", help="live 模式下运行全部 30 条用例")
    # --output：可选 Markdown 报告输出文件路径
    parser.add_argument("--output", default="", help="将 Markdown 报告写入指定路径")
    # 解析命令行参数并通过 asyncio.run 启动异步主协程，透传其返回的退出码
    return asyncio.run(_main(parser.parse_args()))


# 仅当脚本作为主程序直接执行时触发入口，被其他模块 import 时不产生副作用
if __name__ == "__main__":
    # 将 main() 返回的整型退出码交给 SystemExit，确保 Shell/CI 能正确感知成功(0)或失败(非0)
    raise SystemExit(main())
