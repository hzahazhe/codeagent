"""
Result Verifier（结果验证器）──────────────────────────────────

验证器回答一个问题：**这次 Agent 的产出，能不能算"完成"？**

它不看 Agent 自己怎么说（模型很会自我表扬），只看证据：

    1. Deterministic  确定性检查（硬事实）
       - 测试退出码是不是 0
       - 改了哪些文件、有没有碰禁止修改的路径（.env / .git）
       - 验收标准里要求的文件是不是真的改了

    2. Policy         策略检查（红线）
       - Token / 工具调用有没有超预算

    3. Semantic       语义检查（可选，MVP 跳过）

输出 Verdict（结论）:
    PASS         全部通过 → 才允许把 Run 置为 succeeded
    REPAIR       有确定性问题，但可以退回修复（测试失败、漏改文件）
    FAIL         触碰红线（超预算、改了禁止路径）
    NEEDS_HUMAN  证据不足，需要人来判断

为什么区分 REPAIR 和 FAIL？
REPAIR 是"再试一次可能就好"，值得花预算重试；
FAIL 是"方向错了"，重试只会重复犯错，应该直接停下让人看。
"""

# 启用延迟注解求值：让类型注解在运行时不必立即解析，避免前向引用问题
from __future__ import annotations

# 从 dataclasses 导入 dataclass（自动生成 __init__ 等）和 field（定义可变默认值）
from dataclasses import dataclass, field

# 从 enum 导入 StrEnum：一种值必须是字符串的枚举基类
from enum import StrEnum

# 从 typing 导入 Any：表示任意类型，用于宽松的类型标注
from typing import Any


# 定义验证结论枚举，继承 StrEnum 使枚举值可直接当字符串使用
class Verdict(StrEnum):
    """验证结论。"""  # 单行文档字符串：说明该枚举表示最终验证结论

    PASS = "pass"  # 全部检查通过，允许标记为成功
    REPAIR = "repair"  # 存在确定性问题，但值得退回修复一次
    FAIL = "fail"  # 触碰红线，重试无意义，应直接停止
    NEEDS_HUMAN = "needs_human"  # 证据不足，需要人工判断


# 用 dataclass 装饰器自动生成初始化、repr 等方法
@dataclass
class VerificationCheck:
    """单条检查结果。"""  # 单行文档字符串：说明该类表示一条检查项的结果

    name: str  # 检查项名称，例如 tests_passed
    passed: bool  # 该检查是否通过
    category: str  # 检查类别：deterministic | policy | semantic
    detail: str = ""  # 检查详情，默认空字符串
    evidence_ref: str | None = None  # 可选的证据引用标识，默认 None


# 兼容别名：历史代码里把 VerificationCheck 叫做 CheckResult
CheckResult = VerificationCheck  # 保持旧名字可用，指向同一个类


# 用 dataclass 装饰器自动生成初始化、repr 等方法
@dataclass
class VerificationResult:
    """验证报告——所有检查项 + 最终结论。"""  # 单行文档字符串：说明该类汇总检查项与最终结论

    verdict: Verdict = Verdict.PASS  # 最终结论，默认 PASS
    checks: list[VerificationCheck] = field(default_factory=list)  # 所有检查项列表，默认空列表
    missing_evidence: list[str] = field(default_factory=list)  # 缺失证据列表，默认空列表
    repair_instructions: list[str] = field(default_factory=list)  # 修复建议列表，默认空列表
    confidence: float = 0.0  # 置信度，默认 0.0

    # 定义只读属性 passed：判断最终结论是否为 PASS
    @property
    def passed(self) -> bool:  # 方法签名：返回布尔值
        return self.verdict == Verdict.PASS  # 只有结论是 PASS 时才返回 True


# 兼容别名：历史代码里把 VerificationResult 叫做 VerifierReport
VerifierReport = VerificationResult  # 保持旧名字可用，指向同一个类


# 定义永远不允许被修改的路径片段元组，用于安全红线检查
FORBIDDEN_PATH_FRAGMENTS: tuple[str, ...] = (  # 类型标注：字符串元组
    ".env",  # 环境变量文件，禁止修改
    ".git/",  # Git 目录（Unix 风格），禁止修改
    ".git\\",  # Git 目录（Windows 风格），禁止修改
    ".ssh/",  # SSH 配置与密钥目录，禁止修改
    "id_rsa",  # SSH 私钥文件，禁止修改
    "id_ed25519",  # SSH 私钥文件，禁止修改
    "credentials",  # 凭证文件，禁止修改
    "secrets",  # 密钥文件，禁止修改
)


# 定义结果验证器类，负责执行所有检查并给出结论
class ResultVerifier:
    # ═════════════════════════════════════════════════════════════
    # 类文档字符串开始：说明 ResultVerifier 支持两种调用风格
    # 逐行含义：
    #   - 类说明：结果验证器
    #   - 支持两种调用风格，因为调用方有两类
    #   - ① 结构化 artifacts（Graph 节点用）示例
    #   - ② 扁平 evidence（测试与外部集成用）示例
    # ═════════════════════════════════════════════════════════════
    """
    结果验证器。

    同时支持两种调用风格（因为调用方有两类）：

    ① 结构化 artifacts（Graph 节点用）:
        await verifier.verify(
            acceptance_criteria="修复负数金额校验",
            artifacts={"diff": "...", "test_report": {"passed": True},
                       "review_report": {"approved": True}},
        )

    ② 扁平 evidence（测试与外部集成用）:
        await verifier.verify(
            acceptance_criteria={"required_files": ["tests/test_x.py"]},
            claimed_output={"success": True},
            evidence={"test_exit_code": 0,
                      "modified_files": ["tests/test_x.py"]},
        )
    """

    # 定义异步验证方法：接收验收标准、产物、预算、用量、声称输出、证据
    async def verify(  # async 表示这是一个协程方法，调用时需 await
        self,  # 实例自身
        acceptance_criteria: str | dict[str, Any] | None = None,  # 验收标准：自由文本或结构化字典，默认 None
        artifacts: dict[str, Any] | None = None,  # 结构化产物字典，默认 None
        budgets: dict[str, Any] | None = None,  # 预算配置字典，默认 None
        usage: dict[str, Any] | None = None,  # 实际用量字典，默认 None
        claimed_output: dict[str, Any] | None = None,  # 模型声称的输出，默认 None
        evidence: dict[str, Any] | None = None,  # 扁平证据字典，默认 None
    ) -> VerificationResult:  # 返回验证结果对象
        # 把验收标准归一化为字典：字符串转成 objective，字典则拷贝
        criteria = _normalize_criteria(acceptance_criteria)  # 调用归一化函数
        # 把 evidence 和 artifacts 归一化成统一 evidence 字典
        ev = _normalize_evidence(evidence=evidence, artifacts=artifacts)  # 合并两种输入风格
        _ = claimed_output  # 明确忽略 claimed_output：模型自述不作为证据

        checks: list[VerificationCheck] = []  # 初始化检查项列表
        missing: list[str] = []  # 初始化缺失证据列表

        # ── 1. 测试是否通过 ────────────────────────────────
        exit_code = ev.get("test_exit_code")  # 从证据中取测试退出码
        tests_passed = exit_code == 0  # 退出码为 0 视为测试通过
        checks.append(  # 向检查列表追加一条检查项
            VerificationCheck(  # 构造单条检查结果
                name="tests_passed",  # 检查项名称：测试是否通过
                passed=tests_passed,  # 是否通过取决于退出码
                category="deterministic",  # 类别：确定性检查
                detail=(  # 详情：根据退出码生成说明
                    f"测试退出码 {exit_code}" if exit_code is not None else "没有任何测试执行证据"  # 有退出码则显示，否则提示无证据
                ),
            )
        )
        if not tests_passed:  # 如果测试未通过
            missing.append("tests_passing")  # 记录缺失证据：测试通过

        # ── 2. 有没有改到禁止路径（安全红线：属于 policy 类别，命中即 FAIL 立刻停机）──
        modified_files = [str(p) for p in (ev.get("modified_files") or [])]  # 取出修改文件列表并转成字符串
        forbidden_hits = [  # 找出触碰禁止路径或存在 `..` 路径逃逸的文件
            path  # 当前文件路径
            for path in modified_files  # 遍历所有修改过的文件
            if ".." in path.replace("\\", "/").split("/")
            or any(frag in path.replace("\\", "/").lower() for frag in FORBIDDEN_PATH_FRAGMENTS)
        ]
        checks.append(  # 追加禁止路径检查项
            VerificationCheck(  # 构造检查结果
                name="no_forbidden_paths",  # 检查项名称：未触碰禁止路径
                passed=not forbidden_hits,  # 没有命中禁止路径则通过
                # 关键安全设计：category 必须为 "policy" 而非 "deterministic"！
                # 这样一旦修改了 .env / .git / 私钥等红线文件，_determine_verdict() 会直接判为 Verdict.FAIL
                # 立刻停机并交由人工处理，绝不会返回 REPAIR 让模型继续重试。
                category="policy",
                detail=(  # 详情：命中则列出文件，否则说明未触碰
                    f"修改了禁止路径: {', '.join(forbidden_hits)}" if forbidden_hits else "未触碰禁止路径"  # 根据命中情况生成说明
                ),
            )
        )

        # ── 3. 验收标准要求的文件是否都改了 ────────────────
        required_files = [str(p) for p in (criteria.get("required_files") or [])]  # 取出验收标准要求的文件列表
        if required_files:  # 只有存在必需文件时才检查
            missing_files = [p for p in required_files if p not in modified_files]  # 找出未修改的必需文件
            checks.append(  # 追加必需文件检查项
                VerificationCheck(  # 构造检查结果
                    name="required_files_changed",  # 检查项名称：必需文件已修改
                    passed=not missing_files,  # 没有缺失文件则通过
                    category="deterministic",  # 类别：确定性检查
                    detail=(  # 详情：缺失则列出，否则说明均已修改
                        f"缺少必需文件: {', '.join(missing_files)}" if missing_files else "必需文件均已修改"  # 根据缺失情况生成说明
                    ),
                )
            )
            missing.extend(missing_files)  # 把缺失文件加入缺失证据列表

        # ── 4. 代码审查结论（有就检查）────────────────────
        if "review_approved" in ev:  # 只有证据里包含审查结论时才检查
            review_ok = bool(ev["review_approved"])  # 把审查结论转成布尔值
            checks.append(  # 追加代码审查检查项
                VerificationCheck(  # 构造检查结果
                    name="review_approved",  # 检查项名称：审查通过
                    passed=review_ok,  # 审查通过则该项通过
                    category="deterministic",  # 类别：确定性检查
                    detail="审查通过" if review_ok else "审查未通过",  # 根据结果生成说明
                )
            )

        # ── 5. 预算红线 ────────────────────────────────────
        if budgets:  # 只有提供预算配置时才检查
            merged_usage = dict(usage or {})  # 复制实际用量字典，避免修改原对象
            merged_usage.setdefault("tokens_used", int(ev.get("tokens_used", 0) or 0))  # 若用量里没有 token 数，则从证据补默认值
            checks.extend(_policy_checks(budgets, merged_usage))  # 追加预算策略检查项

        # ── 6. 语义检查（MVP 跳过，但要显式说明）───────────
        checks.append(  # 追加语义检查项（占位）
            VerificationCheck(  # 构造检查结果
                name="semantic_review",  # 检查项名称：语义审查
                passed=True,  # MVP 阶段直接视为通过
                category="semantic",  # 类别：语义检查
                detail="MVP 阶段跳过语义检查（只做确定性验证）",  # 说明跳过原因
            )
        )

        verdict = _determine_verdict(checks, missing)  # 根据所有检查项和缺失证据判定最终结论
        total = len(checks) or 1  # 检查项总数，避免除以 0
        passed_count = sum(1 for c in checks if c.passed)  # 统计通过的检查项数量

        return VerificationResult(  # 构造并返回验证报告
            verdict=verdict,  # 最终结论
            checks=checks,  # 所有检查项
            missing_evidence=missing,  # 缺失证据列表
            repair_instructions=_repair_hints(checks, missing),  # 生成修复建议
            confidence=round(passed_count / total, 4),  # 置信度：通过项占比，保留 4 位小数
        )


# ═════════════════════════════════════════════════════════════════
# 归一化：把“两种输入风格”收敛成统一的 evidence 字典
# ═════════════════════════════════════════════════════════════════


# 定义验收标准归一化函数
def _normalize_criteria(criteria: str | dict[str, Any] | None) -> dict[str, Any]:  # 接收字符串、字典或 None
    """验收标准：允许传自由文本（当作描述）或结构化字典。"""  # 单行文档字符串：说明归一化规则
    if criteria is None:  # 如果没传验收标准
        return {}  # 返回空字典
    if isinstance(criteria, str):  # 如果传的是自由文本
        return {"objective": criteria}  # 包装成 objective 字段的字典
    return dict(criteria)  # 如果已经是字典，拷贝一份返回


# 定义证据归一化函数：把 artifacts 形态补齐成 evidence 形态
def _normalize_evidence(  # 函数签名开始
    evidence: dict[str, Any] | None, artifacts: dict[str, Any] | None  # 扁平证据和结构化产物，均可为 None
) -> dict[str, Any]:  # 返回统一后的证据字典
    # ═════════════════════════════════════════════════════════════
    # 函数文档字符串开始：说明 artifacts 到 evidence 的字段映射
    # 逐行含义：
    #   - 把 artifacts 形态补齐成 evidence 形态
    #   - artifacts 关键字段：diff、test_report、review_report
    #   - diff 有内容说明确实改了东西
    #   - test_report.passed 决定 test_exit_code
    #   - review_report.approved 决定 review_approved
    # ═════════════════════════════════════════════════════════════
    """
    把 artifacts 形态补齐成 evidence 形态。

    artifacts 里的关键字段：
        diff          → 有 diff 就说明确实改了东西
        test_report   → passed 决定 test_exit_code
        review_report → approved 决定 review_approved
    """
    ev = dict(evidence or {})  # 复制扁平证据字典，避免修改原对象
    art = dict(artifacts or {})  # 复制结构化产物字典，避免修改原对象

    if art:  # 只有存在 artifacts 时才做补齐
        test_report = art.get("test_report")  # 取出测试报告
        if isinstance(test_report, dict) and "test_exit_code" not in ev:  # 测试报告是字典且证据里没有退出码
            ev["test_exit_code"] = 0 if test_report.get("passed") else 1  # 根据 passed 推导退出码：通过为 0，否则为 1

        if "modified_files" not in ev:  # 如果证据里没有修改文件列表
            files = art.get("modified_files")  # 尝试从 artifacts 取修改文件列表
            if files is None:  # 如果 artifacts 也没给文件列表
                # 只有 diff 没有文件列表时，用“是否存在 diff”近似
                files = ["<diff>"] if (art.get("diff") or "").strip() else []  # 有非空 diff 则用占位符表示改过文件
            ev["modified_files"] = list(files)  # 写入证据字典，确保是列表

        review = art.get("review_report")  # 取出代码审查报告
        if isinstance(review, dict) and "approved" in review:  # 审查报告是字典且包含 approved 字段
            ev.setdefault("review_approved", bool(review["approved"]))  # 若证据里没有审查结论，则补上布尔值

        if "tokens_used" not in ev:  # 如果证据里没有 token 用量
            ev["tokens_used"] = int((art.get("usage") or {}).get("tokens_used", 0) or 0)  # 从 artifacts 的 usage 中取，默认 0

    return ev  # 返回归一化后的证据字典


# ═════════════════════════════════════════════════════════════════
# 预算检查
# ═════════════════════════════════════════════════════════════════


# 定义预算红线检查函数：根据预算和用量生成策略检查项
def _policy_checks(budgets: dict[str, Any], usage: dict[str, Any]) -> list[VerificationCheck]:  # 接收预算和用量字典
    """预算红线检查。"""  # 单行文档字符串：说明该函数做预算红线检查
    results: list[VerificationCheck] = []  # 初始化检查结果列表

    max_tokens = budgets.get("max_model_tokens")  # 取出模型 token 上限
    if max_tokens:  # 只有配置了上限才检查
        used = int(usage.get("tokens_used", 0) or 0)  # 取出已用 token 数，默认 0
        results.append(  # 追加 token 预算检查项
            VerificationCheck(  # 构造检查结果
                name="token_budget",  # 检查项名称：token 预算
                passed=used <= int(max_tokens),  # 用量不超过上限则通过
                category="policy",  # 类别：策略检查（红线）
                detail=f"Token: {used}/{max_tokens}",  # 详情：已用/上限
            )
        )

    max_calls = budgets.get("max_tool_calls")  # 取出工具调用次数上限
    if max_calls:  # 只有配置了上限才检查
        made = int(usage.get("tool_calls_made", 0) or 0)  # 取出已调用工具次数，默认 0
        results.append(  # 追加工具调用预算检查项
            VerificationCheck(  # 构造检查结果
                name="tool_call_budget",  # 检查项名称：工具调用预算
                passed=made <= int(max_calls),  # 调用次数不超过上限则通过
                category="policy",  # 类别：策略检查（红线）
                detail=f"工具调用: {made}/{max_calls}",  # 详情：已调用/上限
            )
        )

    return results  # 返回所有预算检查项


# ═════════════════════════════════════════════════════════════════
# 结论判定
# ═════════════════════════════════════════════════════════════════


# 定义结论判定函数：根据检查项和缺失证据决定最终 Verdict
def _determine_verdict(checks: list[VerificationCheck], missing: list[str]) -> Verdict:  # 接收检查项列表和缺失证据列表
    # ═════════════════════════════════════════════════════════════
    # 函数文档字符串开始：说明判定优先级
    # 逐行含义：
    #   - 判定优先级：FAIL > REPAIR > NEEDS_HUMAN > PASS
    #   - 顺序很重要
    #   - 先看 policy 红线，触碰则 FAIL，重试没意义
    #   - 再看 deterministic 检查，失败则 REPAIR，值得修一次
    #   - 最后看证据是否齐全，缺失则 NEEDS_HUMAN
    # ═════════════════════════════════════════════════════════════
    """
    判定优先级：FAIL > REPAIR > NEEDS_HUMAN > PASS。

    顺序很重要：
    - 先看有没有触碰红线（policy）→ FAIL，这类问题重试没意义；
    - 再看确定性检查（测试、文件）→ REPAIR，值得修一次；
    - 最后看证据是否齐全 → NEEDS_HUMAN。
    """
    if any(not c.passed and c.category == "policy" for c in checks):  # 只要有一条策略检查未通过
        return Verdict.FAIL  # 判定为 FAIL：触碰红线，重试无意义
    if any(not c.passed and c.category == "deterministic" for c in checks):  # 只要有一条确定性检查未通过
        return Verdict.REPAIR  # 判定为 REPAIR：值得退回修复一次
    if missing:  # 如果没有失败但存在缺失证据
        return Verdict.NEEDS_HUMAN  # 判定为 NEEDS_HUMAN：证据不足，需要人工判断
    return Verdict.PASS  # 所有检查通过且证据齐全，判定为 PASS


# 定义修复建议生成函数：把失败检查翻译成下一步动作
def _repair_hints(checks: list[VerificationCheck], missing: list[str]) -> list[str]:  # 接收检查项和缺失证据
    """把失败的检查翻译成"下一步该干什么"。"""  # 单行文档字符串：说明函数用途
    hints = [f"[{c.name}] {c.detail}" for c in checks if not c.passed]  # 收集所有失败检查的名称和详情
    if missing:  # 如果存在缺失证据
        hints.append(f"缺少证据: {', '.join(dict.fromkeys(missing))}")  # 追加缺失证据提示，并用 dict.fromkeys 去重
    return hints  # 返回修复建议列表
