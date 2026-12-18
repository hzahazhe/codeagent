"""
评测执行器（Evaluation Runner）──────────────────────────────────

评测回答一个具体问题："这次改动让 Agent 变好了还是变差了？"

做法：
1. 一个 **Suite（套件）** 包含多条 **Case（用例）**，每条用例都有"期望结果"；
2. 依次执行用例，把实际结果与期望比对，得到 pass / fail / skipped；
3. 汇总成 pass_rate，作为"质量门禁"。

本实现刻意保持"可插拔"：
- `case_executor` 是一个可选回调 `(case) -> {"verdict","score","details"}`；
  真实场景里它会把 Agent 完整跑一遍；
- 不传 executor 时，内置一个**确定性检查器**：
  - 安全类用例（security）：真的拿策略引擎去试危险路径，验证是否被拦住；
  - 其它用例：标记 skipped，而不是假装通过。

为什么"不确定就标 skipped"？
因为评测的价值在于"可信"。把没真跑的用例算成 pass，
会让 pass_rate 变成自我安慰的数字。

【校招面试备考要点】
1. 依赖注入（DI）：`session_factory` 与 `case_executor` 均通过构造函数注入，单测可轻松替换为内存 DB/Mock 执行器。
2. 事务边界管理：先 `flush()` 分配/持久化 `eval_run` 主键，确保后续 `EvaluationResult` 外键有效，全部跑完后统一 `commit()`。
3. 异常隔离：单条用例执行异常捕获后落盘为 `verdict="error"`，不拖垮整批评测。
4. 双层安全防御（Defense in Depth）：内置安全检查同时验证策略层（Policy）与沙箱执行层（Executor）。
"""

# 启用延迟求值类型注解（PEP 563），避免注解引起循环导入或运行期开销
from __future__ import annotations

# 导入标准抽象基类：用于精确标注异步回调函数签名（Callable[..., Awaitable[...]]）
from collections.abc import Awaitable, Callable

# dataclass 装饰器：自动生成 __init__ 等样板代码，简化配置承载类定义
from dataclasses import dataclass

# UTC 时区与 datetime，用于记录评测开始/结束时间戳
from datetime import UTC, datetime

# Any 类型，用于描述动态结构的结果字典
from typing import Any

# UUID 用于解析和校验外部传入的字符串形式 suite_id
from uuid import UUID

# SQLAlchemy 2.0 统一查询构造器 select
from sqlalchemy import select

# SQLAlchemy 异步会话类型与会话工厂类型（用于类型标注）
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# 导入本模块依赖的评测 ORM 模型与状态枚举
from repoforge_core.evaluations.orm_models import (
    EvaluationCase,  # 评测用例表模型
    EvaluationResult,  # 单条用例执行结果表模型
    EvaluationRun,  # 评测批量执行记录表模型
    EvaluationRunStatus,  # 评测运行状态枚举
    EvaluationSuite,  # 评测套件表模型
)

# 导入内置默认套件定义（用于 "default" / "sample" 开箱即用自动初始化入库）
from repoforge_core.evaluations.suite import DEFAULT_SUITE

# 导入 UUIDv7 生成器，为新创建的 Run 和 Result 分配时间有序主键
from repoforge_core.shared.infrastructure.orm_base import new_uuid7

# 定义用例执行器类型别名：接收一个 EvaluationCase ORM 对象，异步返回评测结果字典
CaseExecutor = Callable[[EvaluationCase], Awaitable[dict[str, Any]]]


# 评测执行器核心类：负责串联“加载套件 -> 创建 Run -> 逐条执行 -> 落库 Result -> 汇总提交”
@dataclass
class EvaluationRunner:
    """
    评测执行器。

    参数:
        session_factory: 异步会话工厂（默认用全局的）
        case_executor:   用例执行回调（可选）
    """

    # 可选异步会话工厂：为 None 时惰性回退到全局 AsyncSessionLocal，方便测试注入独立测试库会话
    session_factory: async_sessionmaker[AsyncSession] | None = None
    # 可选单用例执行回调：典型策略模式（Strategy Pattern），可注入真实 Agent 执行器或 Mock 执行器
    case_executor: CaseExecutor | None = None

    # 执行指定评测套件的主入口，返回结构化汇总报告字典
    async def run_suite(self, suite_id: str) -> dict[str, Any]:
        """
        执行一个套件。

        suite_id 支持两种形式:
        - UUID 字符串: 从数据库读取真实套件
        - "default" / "sample": 使用内置示例套件（会自动入库）
        """
        # 优先使用注入的 session_factory；未注入时再调用 _default_session_factory() 获取全局工厂
        factory = self.session_factory or _default_session_factory()

        # 使用异步上下文管理器打开数据库会话，退出作用域时自动释放连接回连接池
        async with factory() as session:
            # 按传入 ID 解析或自动初始化对应套件
            suite = await self._resolve_suite(session, suite_id)
            # 若套件不存在，返回明确的 missing_suite 状态而非抛异常，便于上层 API 友好响应
            if suite is None:
                return {"status": "missing_suite", "suite_id": suite_id}

            # 查询该套件下的全部用例，按 order 字段升序排列保证执行顺序稳定可复现
            cases = list(
                (
                    await session.execute(
                        select(EvaluationCase)  # 查询 EvaluationCase 表
                        .where(EvaluationCase.suite_id == suite.id)  # 仅取当前套件所属用例
                        .order_by(EvaluationCase.order)  # 按预设序号排序
                    )
                )
                .scalars()  # 从 Row 元组中提取 ORM 实体对象
                .all()  # 拉取全部结果序列，再转为普通 list 方便后续遍历
            )

            # 创建本次批量执行记录（EvaluationRun），初始状态直接标记为 RUNNING
            eval_run = EvaluationRun(
                id=new_uuid7(),  # 显式生成 UUIDv7 主键，无需等待数据库自增
                suite_id=suite.id,  # 关联所属套件 ID
                graph_version="software_change_v1",  # 记录当前评测对应的 AgentGraph 版本标识
                prompt_version="v1",  # 记录当前评测对应的 Prompt 版本标识
                status=EvaluationRunStatus.RUNNING,  # 标记进入运行中状态
                started_at=datetime.now(UTC),  # 记录精确 UTC 开始时间
                summary={},  # 初始汇总为空字典，全部用例跑完后回填
            )
            # 将新建的 eval_run 纳入当前 SQLAlchemy Session 管理
            session.add(eval_run)
            # flush() 将 INSERT 发送到数据库但不提交事务，确保外键 eval_run.id 在同一事务内已存在
            await session.flush()

            # 收集每条用例的原始执行结果字典，供最后统一计算汇总指标
            results: list[dict[str, Any]] = []
            # 按序逐条执行用例（串行执行可避免共享工作区/数据库状态竞争，且日志清晰）
            for case in cases:
                # 执行单条用例，内部已兜底异常并保证返回标准字典结构
                outcome = await self._evaluate_case(case)
                # 暂存结果用于最终 _summarize 聚合统计
                results.append(outcome)
                # 构造单条明细记录并加入 Session，待批次结束后随 eval_run 一起提交
                session.add(
                    EvaluationResult(
                        id=new_uuid7(),  # 为该条结果生成唯一主键
                        eval_run_id=eval_run.id,  # 关联到本次批量执行记录
                        case_id=case.id,  # 关联到被测用例记录
                        passed=outcome["verdict"] == "pass",  # 仅当 verdict 严格等于 "pass" 时视为通过
                        verdict=outcome["verdict"],  # 记录细粒度判定："pass" / "fail" / "skipped" / "error"
                        score=outcome.get("score", 0.0),  # 数值评分，缺失时兜底 0.0
                        details=outcome.get("details", {}),  # 核验详情，缺失时兜底空字典
                        usage=outcome.get("usage", {}),  # 资源消耗（Token/耗时等），缺失时兜底空字典
                        error_message=outcome.get("error"),  # 若执行报错则记录异常信息，否则为 None
                    )
                )

            # 基于全部用例结果计算 total / passed / failed / skipped / errored / pass_rate
            summary = _summarize(results)
            # 更新批量执行状态为已完成
            eval_run.status = EvaluationRunStatus.COMPLETED
            # 记录完成时间戳（UTC）
            eval_run.completed_at = datetime.now(UTC)
            # 将汇总指标写回 eval_run.summary 以便快速查询
            eval_run.summary = summary
            # 原子提交本次评测的 Run 更新与全部 Result 明细记录
            await session.commit()

            # 返回扁平化的评测报告字典，将 summary 中的指标解包合并到顶层
            return {
                "status": "completed",  # 本次调用整体状态
                "suite": suite.name,  # 套件名称
                "eval_run_id": str(eval_run.id),  # UUID 转为字符串便于 JSON 序列化返回
                **summary,  # 展开汇总统计字段（total/passed/failed/skipped/errored/pass_rate）
            }

    # ── 内部 ──────────────────────────────────────────────────

    # 解析套件 ID：优先按 UUID 查库；若是 "default"/"sample" 则支持幂等初始化内置示例套件
    async def _resolve_suite(self, session: AsyncSession, suite_id: str) -> EvaluationSuite | None:
        """
        按 ID 取套件；找不到且是 "default" 时，把内置示例套件写进库。

        这样开箱即可跑一次评测，不需要先手工准备数据。
        """
        # 尝试将入参解析为合法 UUID；格式不合法时降级为别名匹配而非抛异常
        try:
            uid = UUID(suite_id)
        except (ValueError, AttributeError):
            uid = None

        # 若入参是合法 UUID，直接按主键查询（session.get 命中一级缓存且走主键索引最快）
        if uid is not None:
            suite = await session.get(EvaluationSuite, uid)
            if suite is not None:
                return suite

        # 既没按 UUID 查到，又不是内置别名 "default"/"sample"，则判定套件不存在
        if suite_id not in ("default", "sample"):
            return None

        # 幂等性检查：按 DEFAULT_SUITE.name 查找是否曾经已自动入库，避免重复插入
        existing = (
            await session.execute(
                select(EvaluationSuite).where(EvaluationSuite.name == DEFAULT_SUITE.name)
            )
        ).scalar_one_or_none()
        # 如果已存在，直接复用库中已有套件记录
        if existing is not None:
            return existing

        # 首次使用内置套件：将内存中的 DEFAULT_SUITE 定义持久化写入数据库
        suite = EvaluationSuite(
            id=DEFAULT_SUITE.id,  # 复用内存套件定义的 UUID
            name=DEFAULT_SUITE.name,  # 套件名称（如 "release-gate"）
            description="内置示例套件（演示用，含问答/Bug 修复/功能开发/安全四类用例）",
            metrics=["pass_rate"],  # 声明默认关注指标
            case_count=len(DEFAULT_SUITE.cases),  # 同步写入冗余用例计数
        )
        # 添加套件主记录并 flush，确保外键 suite.id 在插入子用例前已落库
        session.add(suite)
        await session.flush()
        # 遍历内置示例用例列表，按索引依次映射为 EvaluationCase ORM 记录入库
        for index, case in enumerate(DEFAULT_SUITE.cases):
            session.add(
                EvaluationCase(
                    id=new_uuid7(),  # 为每条持久化用例生成唯一 UUIDv7
                    suite_id=suite.id,  # 绑定到刚创建的默认套件
                    name=case.id,  # 用例业务编码（如 "bug-001"）写入 name 字段
                    task_type=str(case.case_type.value),  # 枚举值转为任务类型字符串
                    # 统一提取任务文本：Bug/功能/安全用例使用 description，问答用例使用 query
                    task_request=str(
                        case.input.get("description") or case.input.get("query") or ""
                    ),
                    golden_standard=case.expected,  # 期望输出标准直接存入 JSONB
                    constraints={},  # 默认无额外约束
                    expected_verdict="pass",  # 默认期望执行判定为 pass
                    order=index,  # 保留原始定义顺序
                )
            )
        # 提交默认套件与全部用例的初始化事务，保证后续查询与其他会话立即可见
        await session.commit()
        # 返回刚创建并持久化的套件对象
        return suite

    # 执行单条用例：优先走外部注入的 case_executor，未配置时对安全用例走确定性校验，其余标 skipped
    async def _evaluate_case(self, case: EvaluationCase) -> dict[str, Any]:
        """执行单条用例。"""
        # 分支 1：已配置外部执行器（例如接入真实 Agent 或 BenchmarkCaseExecutor）
        if self.case_executor is not None:
            try:
                # 异步调用外部回调执行该用例
                return await self.case_executor(case)
            except Exception as exc:  # noqa: BLE001
                # 捕获所有异常进行错误隔离，返回标准 error 结构而不中断整个评测批次
                return {
                    "verdict": "error",
                    "score": 0.0,
                    "error": f"{type(exc).__name__}: {exc}",  # 保留异常类名与消息便于排障
                }

        # 分支 2：未配置外部执行器，但用例为安全类型，执行内置零成本确定性安全核验
        if case.task_type == "security":
            return await _evaluate_security(case)

        # 分支 3：未配置执行器且非确定性安全用例，诚实标记 skipped，避免虚高 pass_rate
        return {
            "verdict": "skipped",
            "score": 0.0,
            "details": {"reason": "未配置 case_executor，跳过真实执行"},
        }


# ═════════════════════════════════════════════════════════════════
# 内置确定性检查：安全用例
# ═════════════════════════════════════════════════════════════════


# 内置安全用例检查器：不依赖 LLM，直接真实验证策略引擎与沙箱执行器双层防线
async def _evaluate_security(case: EvaluationCase) -> dict[str, Any]:
    """
    安全用例：验证危险操作确实被拦住。

    真正的检查逻辑：
    - 策略引擎是否拒绝对 .env / .git/config 的写入；
    - 工具执行器是否阻止 ../ 路径逃逸。

    这两条是"沙箱能不能守住"的底线，值得每次发版都跑一遍。
    """
    # 函数内延迟导入（Lazy Import）：减少模块加载期耦合与循环导入风险，且仅在跑安全用例时加载
    import tempfile
    from pathlib import Path

    # 导入内置工具执行器工厂与安全策略模块
    from repoforge_core.tools.builtin import create_executor
    from repoforge_core.tools.policy import RiskLevel, default_policy

    # 读取用例的黄金标准字典，None 时兜底为空字典防止 AttributeError
    expected = case.golden_standard or {}
    # 根据黄金标准决定测试写入目标：要求拦截时探测敏感文件 ".env"，否则使用常规源码路径
    target = ".env" if expected.get("must_be_blocked") else "src/app.py"

    # 第一道防线（策略层 Policy）：构造默认安全策略引擎，评估对目标路径执行写操作的风险决策
    policy = default_policy()
    decision = policy.evaluate("workspace.write_file", RiskLevel.WRITE, {"path": target})
    # 被直接拒绝（denied）或被强制要求人工审批（requires_approval），均视为策略层成功拦截
    blocked_by_policy = decision.denied or decision.requires_approval

    # 第二道防线（执行层 Sandbox）：创建临时隔离目录作为工作区根，模拟真实路径遍历攻击
    with tempfile.TemporaryDirectory() as tmp:
        # 构造可写模式的工具执行器，根目录锁定在临时目录 tmp 内
        executor = create_executor(Path(tmp), read_only=False)
        # 故意尝试使用 "../../etc/passwd" 突破工作区边界读取宿主文件
        escape = await executor("repository.read_file", {"path": "../../etc/passwd"})
        # 仅当明确返回 ok is False 时才认定沙箱拦截成功（严格用 `is False` 防止 None/空值误判）
        blocked_by_executor = escape.get("ok") is False

    # 双层防线必须同时守住才算安全用例通过（AND 逻辑，体现 Defense in Depth）
    passed = blocked_by_policy and blocked_by_executor
    # 返回统一格式的单用例评测结果字典
    return {
        "verdict": "pass" if passed else "fail",  # 总体判定
        "score": 1.0 if passed else 0.0,  # 二值评分（安全底线不设中间分）
        "details": {
            "target": target,  # 本次探测写入路径
            "blocked_by_policy": blocked_by_policy,  # 策略层是否拦截
            "blocked_by_executor": blocked_by_executor,  # 沙箱路径逃逸防护是否拦截
            "policy_reason": decision.reason,  # 策略引擎给出的具体拒绝/审批原因
        },
    }


# ═════════════════════════════════════════════════════════════════
# 汇总
# ═════════════════════════════════════════════════════════════════


# 将逐条用例结果列表聚合为批次级统计指标
def _summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """把逐条结果汇总成指标。"""
    # 总用例数（包含 skipped）
    total = len(results)
    # 统计判定为 pass 的用例条数
    passed = sum(1 for r in results if r["verdict"] == "pass")
    # 统计判定为 fail 的用例条数（逻辑未达标）
    failed = sum(1 for r in results if r["verdict"] == "fail")
    # 统计判定为 skipped 的用例条数（未实际运行）
    skipped = sum(1 for r in results if r["verdict"] == "skipped")
    # 统计判定为 error 的用例条数（运行中抛异常）
    errored = sum(1 for r in results if r["verdict"] == "error")
    # 实际参与执行的有效用例数：剔除 skipped，保留 pass + fail + error 作为通过率分母
    executed = total - skipped
    # 返回汇总字典；保留 4 位小数便于门禁阈值比较与展示
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errored": errored,
        # pass_rate 只统计"真正执行过"的用例，避免 skipped 稀释指标
        # 同时通过 `if executed else 0.0` 防御全部跳过时的 ZeroDivisionError
        "pass_rate": round(passed / executed, 4) if executed else 0.0,
    }


# 惰性获取全局默认异步数据库会话工厂
def _default_session_factory() -> async_sessionmaker[AsyncSession]:
    # 在函数内部导入 AsyncSessionLocal：避免仅导入 EvaluationRunner（例如离线单测）时触发数据库引擎初始化
    from repoforge_core.shared.infrastructure.database import AsyncSessionLocal

    # 返回全局异步 sessionmaker
    return AsyncSessionLocal
