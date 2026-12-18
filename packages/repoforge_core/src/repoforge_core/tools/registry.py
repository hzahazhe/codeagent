"""
Tool Registry（工具注册表）──────────────────────────────────────

注册表回答三个问题：
1. 系统里有哪些工具？（name → spec）
2. 每个工具怎么描述给模型看？（description + input_schema）
3. 每个工具多危险、要多久、是否幂等？（risk / timeout / idempotency）

约定：
- 工具名用 `域.动作` 命名，例如 `repository.read_file`、`workspace.run_tests`；
- `input_schema` 是标准 JSON Schema，直接喂给模型的 function calling；
- `risk` 决定策略引擎怎么处理，不要在这里写业务判断。

Agent Profile 里写的 `allowed_tools` 必须都能在这里查到，
否则 Harness 发给模型的工具清单会静默少一项——所以本文件末尾
有一个 `validate_profiles()` 自检函数，测试里会调用它。
"""

from __future__ import annotations  # 延迟求值类型注解，支持新式类型写法并降低循环导入风险

from dataclasses import dataclass  # 数据类装饰器，用于声明不可变的工具规格元信息 ToolSpec
from enum import StrEnum  # Python 3.11+ 字符串枚举基类，成员本身即为 str，JSON 序列化开箱即用
from typing import Any  # 动态 JSON Schema 字典值类型注解

from repoforge_core.tools.policy import RiskLevel  # 工具风险等级枚举（READ / WRITE / EXECUTE 等），供策略引擎决策


class IdempotencyKind(StrEnum):
    """
    幂等性类型。

    工程意义：Agent 执行中出现网络抖动、超时或 Worker 重启时，
    调度层需要依据幂等分类决定能否自动安全重试，避免把有副作用的写操作重复跑多次。
    """

    SAFE = "safe"  # 重复执行结果相同（只读操作，无副作用，可放心自动重试）
    KEYED = "keyed"  # 相同参数+相同 key 只执行一次（有副作用，需依赖幂等键去重防重放）
    NONE = "none"  # 不保证幂等，重试需谨慎（例如非确定性外部动作）


@dataclass(frozen=True)  # 冻结为不可变对象，保证工具元数据在运行期不会被单个 Agent 实例意外篡改
class ToolSpec:
    """一个工具的规格说明（元数据契约，不包含具体执行代码）。"""

    name: str  # 全局唯一工具名，约定格式为 `域.动作`（如 `repository.read_file`）
    description: str  # 给 LLM 阅读的自然语言功能说明，直接影响模型的工具选择准确率
    input_schema: dict[str, Any]  # 标准 JSON Schema，用于生成 Function Calling 参数定义并校验入参
    output_schema: dict[str, Any] = None  # type: ignore[assignment]  # 输出结构 Schema；默认 None 并在 __post_init__ 兜底为通用对象
    risk: RiskLevel = RiskLevel.READ  # 风险级别，策略引擎据此决定直接放行、只读拦截还是人工审批
    timeout_seconds: int = 30  # 工具级默认超时时间（秒），供调用治理与监控参考
    idempotency: IdempotencyKind = IdempotencyKind.NONE  # 幂等性分类，指导失败重试策略

    def __post_init__(self) -> None:
        # 允许省略 output_schema，默认就是"任意对象"
        # 因为 frozen=True 禁止直接写 `self.output_schema = ...`，这里必须通过 object.__setattr__ 完成初始化兜底
        if self.output_schema is None:
            object.__setattr__(self, "output_schema", {"type": "object"})


def _spec(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
    risk: RiskLevel = RiskLevel.READ,
    timeout: int = 30,
    idempotency: IdempotencyKind = IdempotencyKind.NONE,
) -> ToolSpec:
    """简化 ToolSpec 构造的小工具（减少重复的 JSON Schema 样板代码，符合 DRY 原则）。"""
    # 自动补齐顶层 JSON Schema 固定外壳 {"type": "object", "properties": ...}
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:  # 仅当存在必填字段时才写入 required，保持 Schema 简洁规范
        schema["required"] = required
    # 构造并返回不可变的 ToolSpec 实例
    return ToolSpec(
        name=name,  # 工具唯一标识
        description=description,  # 面向大模型的用途说明
        input_schema=schema,  # 组装好的标准参数 Schema
        risk=risk,  # 风险等级
        timeout_seconds=timeout,  # 超时配置（秒）
        idempotency=idempotency,  # 幂等类别
    )


# ═════════════════════════════════════════════════════════════════
# 内置工具定义
# ═════════════════════════════════════════════════════════════════

# 全局内置工具规格字典：key 与 ToolSpec.name 保持一致，供 ToolRegistry 初始化装载
TOOL_SPECS: dict[str, ToolSpec] = {
    # ── 只读：了解仓库结构 ──────────────────────────────
    "repository.get_structure": _spec(
        "repository.get_structure",  # 工具名：目录树探查入口，通常是 Agent 接手任务后的第一步
        "获取仓库的目录树结构（默认最多 3 层，自动跳过 .git / node_modules 等噪声目录）。",
        {
            "path": {"type": "string", "default": ".", "description": "相对仓库根目录的起始路径"},  # 支持钻取特定子目录
            "max_depth": {"type": "integer", "default": 3},  # 限制递归深度，防超大仓库输出过多节点
            "max_entries": {"type": "integer", "default": 200},  # 限制总条目数，控制 token 消耗
        },
        risk=RiskLevel.READ,  # 纯只读操作
        idempotency=IdempotencyKind.SAFE,  # 无副作用，可安全重试
    ),
    "repository.search_files": _spec(
        "repository.search_files",  # 工具名：按文件名快速定位模块路径
        "按文件名/路径关键字查找文件。",
        {
            "query": {"type": "string", "description": "文件名关键字，支持 glob，如 *agent*.py"},  # 必填检索词或通配符
            "limit": {"type": "integer", "default": 20},  # 返回路径条数上限
        },
        required=["query"],  # query 必须提供
        risk=RiskLevel.READ,  # 纯只读操作
        idempotency=IdempotencyKind.SAFE,  # 可安全重试
    ),
    "repository.search_code": _spec(
        "repository.search_code",  # 工具名：代码全文检索（等价轻量级 grep）
        "在文件内容中检索文本或正则，返回命中的文件、行号与该行内容。",
        {
            "query": {"type": "string", "description": "要检索的文本或正则表达式"},  # 搜索关键词或正则模式
            "glob": {"type": "string", "default": "*", "description": "限定文件类型，如 *.py"},  # 缩小扫描范围提速并降噪
            "regex": {"type": "boolean", "default": False},  # 默认字面量不区分大小写，避免模型误写正则报错
            "limit": {"type": "integer", "default": 40},  # 命中条数上限，避免常见词刷屏
        },
        required=["query"],  # 必须提供待检索内容
        risk=RiskLevel.READ,  # 纯只读操作
        timeout=20,  # 全文扫描可能涉及数百文件，给 20 秒超时
        idempotency=IdempotencyKind.SAFE,  # 无副作用，安全幂等
    ),
    "repository.read_file": _spec(
        "repository.read_file",  # 工具名：按行区间精读源码，避免整文件一次性塞爆上下文
        "读取仓库中的文件内容，支持按行号区间读取。",
        {
            "path": {"type": "string"},  # 相对仓库根目录的目标文件路径
            "start_line": {"type": "integer", "default": 1},  # 起始行号（1-based）
            "end_line": {"type": "integer", "default": 400},  # 结束行号，默认单次最多 400 行防上下文溢出
        },
        required=["path"],  # 必须指定文件路径
        risk=RiskLevel.READ,  # 纯只读操作
        timeout=10,  # 单文件读取极快，设较短 10 秒超时
        idempotency=IdempotencyKind.SAFE,  # 无副作用，安全幂等
    ),
    "repository.get_symbol": _spec(
        "repository.get_symbol",  # 工具名：基于 AST/正则定位函数与类定义
        "查找某个符号（函数/类/方法）的定义位置与签名。",
        {
            "symbol": {"type": "string", "description": "符号名，如 AgentHarness"},  # 待查符号标识符
            "path": {"type": "string", "default": ".", "description": "限定搜索的子目录"},  # 可限定范围加快检索
        },
        required=["symbol"],  # 必须指定符号名
        risk=RiskLevel.READ,  # 纯只读操作
        timeout=20,  # 需遍历并解析 AST，给 20 秒超时
        idempotency=IdempotencyKind.SAFE,  # 无副作用，安全幂等
    ),
    "repository.get_diff": _spec(
        "repository.get_diff",  # 工具名：查看工作区未提交变更（git diff）
        "查看当前工作区相对基准提交的代码差异（git diff）。",
        {
            "path": {"type": "string", "default": ".", "description": "限定路径"},  # 可只看单个文件或子目录的 diff
            "max_bytes": {"type": "integer", "default": 200000},  # 限制返回字节数，防超大 diff 撑爆上下文
        },
        risk=RiskLevel.READ,  # 只读 Git 状态，不修改仓库
        timeout=30,  # 涉及启动 git 子进程，给 30 秒超时
        idempotency=IdempotencyKind.SAFE,  # 无副作用，安全幂等
    ),
    # ── 写：修改隔离工作区 ──────────────────────────────
    "workspace.write_file": _spec(
        "workspace.write_file",  # 工具名：整文件覆写/新建文件
        "在隔离工作区内整体写入一个文件（适合新建文件或极小文件）。",
        {
            "path": {"type": "string"},  # 目标文件相对路径
            "content": {"type": "string"},  # 完整文件内容
        },
        required=["path", "content"],  # 路径与内容均必填
        risk=RiskLevel.WRITE,  # 写级风险：只读模式下会被执行器与策略层拦截
        timeout=20,  # 文件写入超时 20 秒
        idempotency=IdempotencyKind.KEYED,  # 写操作需通过幂等键防重复执行
    ),
    "workspace.edit_file": _spec(
        "workspace.edit_file",  # 工具名：精准局部搜索替换（一线 Coding Agent 推荐的改码主力工具）
        "在隔离工作区内按唯一原文片段精准局部替换代码（推荐用于修改已有文件，避免整文件覆写截断）。",
        {
            "path": {"type": "string", "description": "相对仓库根目录的文件路径"},  # 目标文件相对路径
            "old_text": {"type": "string", "description": "要替换的精确原代码片段（含缩进）"},  # 锚定替换位置的原始文本
            "new_text": {"type": "string", "description": "替换后的新代码片段"},  # 替换后的目标文本
            "replace_all": {  # 批量替换开关
                "type": "boolean",
                "default": False,
                "description": "是否替换所有匹配项，默认 False（要求唯一匹配）",
            },
        },
        required=["path", "old_text", "new_text"],  # 路径、原文与新文均为必填
        risk=RiskLevel.WRITE,  # 写级风险
        timeout=20,  # 局部读写超时 20 秒
        idempotency=IdempotencyKind.KEYED,  # 重复应用同一 edit 通常会因找不到 old_text 失败，属 keyed 幂等
    ),
    "workspace.apply_patch": _spec(
        "workspace.apply_patch",  # 工具名：通过 git apply 应用标准 unified diff
        "在隔离工作区内应用 unified diff 补丁（git apply）。",
        {
            "patch": {"type": "string", "description": "标准 unified diff 文本"},  # 完整补丁文本
        },
        required=["patch"],  # 补丁文本必填
        risk=RiskLevel.WRITE,  # 写级风险
        timeout=60,  # 包含 dry-run 与真实两次 git apply 子进程调用，给 60 秒超时
        idempotency=IdempotencyKind.KEYED,  # 补丁不能重复打两次，属 keyed 幂等
    ),
    "workspace.list_changes": _spec(
        "workspace.list_changes",  # 工具名：查看工作区脏文件清单（虽在 workspace 域下，但本质为只读）
        "列出当前工作区相对基准提交的所有变更文件（git status --porcelain）。",
        {},  # 无需任何入参
        risk=RiskLevel.READ,  # 仅查询 git status，不改动工作区，故风险等级为 READ
        timeout=20,  # 启动 git 子进程，给 20 秒超时
        idempotency=IdempotencyKind.SAFE,  # 纯只读查询，安全幂等
    ),
    # ── 执行：跑测试 ────────────────────────────────────
    "workspace.run_tests": _spec(
        "workspace.run_tests",  # 工具名：在受控沙箱中执行预定义白名单测试命令
        "在隔离工作区运行测试命令，返回退出码与输出摘要。命令来自白名单 profile。",
        {
            "command_profile": {  # 模型只能选预置档案名，不能传任意 shell 命令，彻底消除命令注入
                "type": "string",
                "default": "pytest",
                "description": "命令档案名：pytest / pytest-quiet / npm-test / make-test",
            },
            "targets": {"type": "array", "items": {"type": "string"}},  # 可选测试文件/目录列表，用于精准跑局部单测提速
            "timeout_seconds": {"type": "integer", "default": 180},  # 单次测试超时秒数（执行器内部还会再封顶 600 秒）
        },
        risk=RiskLevel.EXECUTE,  # 最高执行风险（测试代码可运行任意 Python/JS 逻辑）
        timeout=300,  # 测试套件耗时较长，注册表级超时给 300 秒
        idempotency=IdempotencyKind.KEYED,  # 测试可能写入临时产物或触发副作用，标为 keyed
    ),
}


# ═════════════════════════════════════════════════════════════════
# 注册表
# ═════════════════════════════════════════════════════════════════


class ToolRegistry:
    """工具注册表（内存实现，启动时装载内置规格，也支持运行期动态注册如 MCP 远端工具）。"""

    def __init__(self, specs: dict[str, ToolSpec] | None = None) -> None:
        # 浅拷贝外部传入的 specs 或全局 TOOL_SPECS，防止某次实例调用 register() 污染全局常量字典
        self._specs: dict[str, ToolSpec] = dict(specs) if specs else dict(TOOL_SPECS)

    def get(self, name: str) -> ToolSpec | None:
        # 宽容查询：查不到返回 None，适合可选探测或存在性检查
        return self._specs.get(name)

    def require(self, name: str) -> ToolSpec:
        """取规格，取不到直接抛错（Fail-Fast 原则：配置错误应该尽早暴露）。"""
        spec = self._specs.get(name)  # 按工具名查表
        if spec is None:  # 缺失即立刻抛出 KeyError，阻止静默降级掩盖配置 Bug
            raise KeyError(f"未注册的工具: {name}")
        return spec  # 返回已注册的工具规格

    def all(self) -> list[ToolSpec]:
        # 返回当前注册表中所有工具规格的列表副本（避免外部直接修改内部 dict_values 视图）
        return list(self._specs.values())

    def list_allowed(self, allowed_names: tuple[str, ...]) -> list[ToolSpec]:
        """
        按 Profile 允许清单过滤（严格保持 allowed_names 的原始顺序）。

        为什么保序很重要：发给 LLM 的 tools 数组顺序稳定，
        能最大化利用大模型推理端的 Prompt Prefix / KV Cache 命中率，降低延迟与成本。
        """
        result: list[ToolSpec] = []  # 存放过滤后的有序工具规格列表
        for name in allowed_names:  # 按 Profile 声明顺序遍历允许的工具名
            spec = self._specs.get(name)  # 从注册表检索对应规格
            if spec is not None:  # 仅收录已注册的规格（缺失检测交由 missing / validate_profiles 负责）
                result.append(spec)
        return result  # 返回与 Profile 顺序一致的工具规格列表

    def missing(self, allowed_names: tuple[str, ...]) -> list[str]:
        """返回允许清单里但没注册的工具名（用于启动期与单元测试自检）。"""
        # 遍历允许列表，筛出所有未在当前注册表中登记的工具名
        return [n for n in allowed_names if n not in self._specs]

    def register(self, spec: ToolSpec) -> None:
        # 动态注册或覆盖一个工具规格（例如 MCP 客户端发现远端工具后动态挂载到注册表）
        self._specs[spec.name] = spec


def validate_profiles(registry: ToolRegistry | None = None) -> dict[str, list[str]]:
    """
    自检：每个 Agent Profile 引用的工具是否都已注册。

    返回 {profile_key: [缺失的工具名...]}；空 dict 表示配置一致。
    Harness 组装工具清单时会调用它，避免"工具悄悄消失"的隐性 bug。
    """
    # 在函数内部延迟导入 AGENT_PROFILES，避免 agents.profiles 与 tools.registry 在模块加载阶段发生循环依赖
    from repoforge_core.agents.profiles import AGENT_PROFILES

    reg = registry or ToolRegistry()  # 未传入自定义注册表时，使用默认装载内置规格的注册表
    problems: dict[str, list[str]] = {}  # 汇总存在缺失工具的 Profile 及其缺失清单
    for key, profile in AGENT_PROFILES.items():  # 遍历系统中所有预定义的 Agent 角色配置
        missing = reg.missing(profile.allowed_tools)  # 核对该角色声明的每个工具是否均已注册
        if missing:  # 仅记录存在缺失的 Profile，保持正常情况下返回空 dict（便于 `assert not validate_profiles()`）
            problems[key] = missing
    return problems  # 返回不一致项字典；空字典代表全量校验通过
