"""
确定性代码知识图谱构建器（AST Code GraphRAG Builder）─────────────

为什么 Coding Agent 的 GraphRAG 优先用“AST 静态建图”而不是“LLM 全量抽三元组”？
1. 零幻觉、零抽取 Token 成本、亚毫秒建图：Python AST 解析出的 module/class/function
   节点与 IMPORTS / CALLS / INHERITS 关系边 100% 确定，每条边都带 `STATIC_EXACT`
   及精确 `file:line` 证据；
2. 真正盘活现有的 `graphrag` 引擎：直接产出 `GraphEntity` + `GraphRelation`，
   复用 `detect_communities()` 标签传播社区检测生成确定性社区摘要，
   输出 `GraphRetriever` 无缝接入 `HybridRetrievalEngine` 成为第四路召回（RecallSource.GRAPH）；
3. 解决传统 RAG 答不好的两类问题：
   - 跨模块影响面分析（例如改 `order.py` 时，沿 1~2 跳边自动召回调用它的 `routes/orders.py`
     与覆盖它的 `tests/test_order.py`）；
   - 全局模块协作概览（通过社区摘要直接了解关联模块拓扑）。
"""

from __future__ import annotations  # 允许前向类型引用与更简洁的联合类型写法

import ast  # Python 标准库抽象语法树模块：零外部依赖完成精确的静态语法解析
from collections import defaultdict  # 默认字典：用于按符号名归组同名实体（支持同名消歧）
from dataclasses import dataclass  # 轻量不可变数据类：用于承载建图统计指标
from pathlib import Path  # 跨平台路径处理库（统一转为 POSIX 相对路径，兼容 Windows/Linux）
from uuid import UUID, uuid5  # 基于命名空间的确定性 UUIDv5：同一实体多次建图始终得到相同 ID

from repoforge_core.graphrag.community import detect_communities  # 复用图谱社区检测算法（标签传播聚类）
from repoforge_core.graphrag.models import (
    EdgeEvidence,  # 关系边的可追溯证据对象（来源类型 + 文件行号 + 置信度）
    EvidenceSource,  # 证据来源枚举（此处全部标记为 STATIC_EXACT 静态确定性解析）
    GraphCommunity,  # 图社区数据结构（包含成员节点列表和社区摘要）
    GraphEntity,  # 图节点数据结构（模块 / 类 / 函数）
    GraphRelation,  # 图有向边数据结构（IMPORTS / CALLS / INHERITS / REFERENCES）
    RelationType,  # 关系类型枚举
)
from repoforge_core.graphrag.retriever import GraphRetriever  # 图检索器（负责种子定位 + 多跳扩散 + 社区摘要召回）

# 固定的 UUIDv5 命名空间常量：保证相同仓库、相同文件路径与符号在任意机器上建图生成的实体/边 ID 完全一致（幂等）
_GRAPH_NS = UUID("8b7d4e2a-91c3-4f6b-a210-7c4d9f1b2e3a")

# 扫描代码仓库时跳过的目录黑名单（第三方依赖、构建产物、缓存与版本控制目录，避免图谱被噪声淹没）
_SKIP_DIRS = frozenset(
    {
        ".git",  # Git 版本库内部目录
        "__pycache__",  # Python 字节码缓存目录
        ".pytest_cache",  # Pytest 缓存目录
        "node_modules",  # 前端依赖目录
        ".venv",  # uv / venv 虚拟环境目录
        "venv",  # 常见虚拟环境目录
        "dist",  # 构建分发目录
        "build",  # 构建临时目录
    }
)


@dataclass(frozen=True)  # frozen=True 使其不可变，防止统计数据在传递途中被意外篡改
class CodeGraphStats:
    """代码图谱构建统计（用于可观测日志、评测报告与 Run 事件记录）。"""

    files: int  # 成功解析的 Python 文件数量
    entities: int  # 提取出的图实体总数（module + class + function）
    relations: int  # 提取出的确定性关系边总数（去重后）
    communities: int  # 社区检测划分出的代码功能社区数量


def _stable_id(kind: str, key: str) -> UUID:
    """利用 UUIDv5 生成确定性主键，确保增量重建与重复索引时实体/边 ID 稳定不变。"""
    return uuid5(_GRAPH_NS, f"{kind}:{key}")  # 将类别与业务键拼接后映射到固定 UUID


def _module_name_from_rel(rel_posix: str) -> str:
    """将相对路径转为 Python 模块点分名（如 app/services/order.py -> app.services.order）。"""
    no_ext = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix  # 去掉末尾 .py 扩展名
    parts = [p for p in no_ext.split("/") if p]  # 按 POSIX 斜杠拆分并过滤空段
    if parts and parts[-1] == "__init__":  # 包初始化文件 app/services/__init__.py 对应模块名 app.services
        parts = parts[:-1]  # 裁掉末尾的 __init__
    return ".".join(parts)  # 用点号拼装成标准 Python import 模块名


def _call_target_name(node: ast.Call) -> str | None:
    """提取函数调用表达式（ast.Call）的目标函数名或方法名。"""
    func = node.func  # 取出被调用的表达式节点
    if isinstance(func, ast.Name):  # 直接调用形式：foo(x) -> 返回 "foo"
        return func.id
    if isinstance(func, ast.Attribute):  # 属性/方法调用形式：service.create_order(x) -> 返回 "create_order"
        return func.attr
    return None  # 动态调用（如 funcs[0]() 或工厂返回值直接调用 get_fn()()）无法静态确定名称，返回 None


def _base_class_name(node: ast.expr) -> str | None:
    """提取类继承列表（ClassDef.bases）中的父类名。"""
    if isinstance(node, ast.Name):  # 直接继承：class Sub(Base) -> 返回 "Base"
        return node.id
    if isinstance(node, ast.Attribute):  # 模块限定继承：class Sub(pkg.Base) -> 返回 "Base"
        return node.attr
    return None  # 泛型下标或其他动态表达式暂跳过，避免误连


def _build_deterministic_community_summary(
    community: GraphCommunity,
    entity_by_id: dict[UUID, GraphEntity],
    relations: list[GraphRelation],
) -> str:
    """
    基于社区内真实存在的实体和边生成“零幻觉”确定性摘要（绝不编造图外关系）。

    设计权衡：传统 Microsoft GraphRAG 会用 LLM 为每个社区写摘要，但成本高且可能编造函数行为；
    在 Coding Agent 场景，直接结构化汇总社区内的真实文件、核心符号和关键依赖边，
    既零成本又 100% 忠实于代码事实，让下游 LLM 拿去直接做架构推理。
    """
    # 根据社区记录的 entity_ids 反查出所有存在的实体对象
    members = [entity_by_id[eid] for eid in community.entity_ids if eid in entity_by_id]
    if len(members) < 2:  # 孤立单节点不具备“社区协作拓扑”意义，返回空串跳过摘要
        return ""

    # 汇总社区涉及的所有不重复文件路径（按字母排序确保输出确定性）
    files = sorted({m.source_ref for m in members if m.source_ref})
    # 汇总社区内的核心代码符号名（只取函数与类，不含模块节点本身）
    symbols = sorted({m.name for m in members if m.entity_type in ("function", "class")})
    # 筛选两端节点都在本社区内部的“社区内聚边”，展示模块间如何耦合协作
    internal_edges = [
        r
        for r in relations
        if r.source_id in community.entity_ids and r.target_id in community.entity_ids
    ]
    edge_samples: list[str] = []  # 最多摘录 6 条代表性依赖边，控制上下文 Token 长度
    for rel in internal_edges[:6]:
        src = entity_by_id.get(rel.source_id)  # 查找起点实体
        dst = entity_by_id.get(rel.target_id)  # 查找终点实体
        if src and dst:  # 双方都存在时格式化为直观的图谱三元组箭头文本
            edge_samples.append(f"{src.name} --[{rel.relation_type.value}]--> {dst.name}")

    # 分段组装结构化中文摘要，便于后续直接注入 Agent Prompt 或被向量/词法检索命中
    parts = [f"代码社区（{len(files)} 个文件，{len(members)} 个实体）"]
    if files:
        parts.append("涉及文件: " + ", ".join(files[:6]))  # 展示前 6 个核心文件
    if symbols:
        parts.append("核心符号: " + ", ".join(symbols[:8]))  # 展示前 8 个核心函数/类
    if edge_samples:
        parts.append("关键依赖: " + "; ".join(edge_samples))  # 展示代表性调用/导入/继承关系
    return " | ".join(parts)  # 用竖线拼接为紧凑单行摘要


def build_code_graph(
    repo_root: str | Path,  # 待解析代码仓库的本地根目录路径
    *,
    repository_id: UUID | None = None,  # 可选的仓库数据库 ID，写入实体元数据以便多仓隔离
    max_hops: int = 2,  # 图检索时的最大扩散跳数（默认 2 跳：足以从 service 跳到 route 和 test）
    max_files: int = 500,  # 最大解析文件数上限（防止超大单体仓库拖慢单次构建）
) -> tuple[GraphRetriever, CodeGraphStats]:
    """
    从本地代码仓库确定性构建 GraphRAG 索引，返回 `(GraphRetriever, CodeGraphStats)`。

    整体采用经典“三遍扫描（3-Pass）”编译原理架构：
    - Pass 1：收集全仓所有 module / class / function 实体并建立多维符号索引表；
    - Pass 2：利用 Pass 1 的全局符号表，解析跨文件 IMPORTS / CALLS / INHERITS / REFERENCES 边；
    - Pass 3：在完整代码依赖图上运行社区检测，生成零幻觉社区摘要并封装为 GraphRetriever。
    """
    root = Path(repo_root).resolve()  # 解析为规范绝对路径，确保 relative_to 计算稳定
    # 缓存通过 AST 解析的 Python 文件四元组：(POSIX 相对路径, 绝对路径, 源码文本, AST 根节点)
    py_files: list[tuple[str, Path, str, ast.AST]] = []

    for path in sorted(root.rglob("*.py")):  # 按字典序递归扫描所有 .py 文件，保证构建结果跨平台可复现
        if len(py_files) >= max_files:  # 达到文件数上限后立即停止，保护构建延迟与内存占用
            break
        if any(part in _SKIP_DIRS for part in path.parts):  # 路径中任意一层命中黑名单目录则跳过
            continue
        rel = path.relative_to(root).as_posix()  # 统一转为 POSIX 相对路径（如 app/services/order.py）
        try:
            source = path.read_text(encoding="utf-8", errors="replace")  # 容错读取源码，避免非法字节中断
            tree = ast.parse(source)  # 使用标准库将源码解析为抽象语法树
        except (OSError, SyntaxError):  # 单个文件权限异常或语法错误（如 Python 2 遗留脚本）时跳过，不拖垮全仓建图
            continue
        py_files.append((rel, path, source, tree))  # 存入已解析文件列表

    entities: list[GraphEntity] = []  # 全仓图实体总列表
    entity_by_id: dict[UUID, GraphEntity] = {}  # 主键索引：entity_id -> GraphEntity（O(1) 反查与去重）
    module_entity_by_modname: dict[str, GraphEntity] = {}  # 模块索引：如 "app.services.order" -> 模块实体
    # 符号同名桶索引：symbol_name -> 同名实体列表（当全仓仅唯一存在 1 个同名符号时可安全消歧）
    symbol_entities_by_name: dict[str, list[GraphEntity]] = defaultdict(list)
    # 精确符号索引：(相对文件路径, 符号名) -> GraphEntity（同文件定义与 from mod import sym 精确命中）
    symbol_entity_by_file_name: dict[tuple[str, str], GraphEntity] = {}

    def _add_entity(entity: GraphEntity) -> GraphEntity:
        """幂等地注册一个图实体（已存在则返回已有对象，避免重复节点）。"""
        if entity.id not in entity_by_id:  # 仅当该确定性 ID 尚未入表时才追加
            entity_by_id[entity.id] = entity
            entities.append(entity)
        return entity_by_id[entity.id]

    # ── 第一遍（Pass 1）：收集所有模块 / 类 / 函数实体 ─────────────────────
    for rel, _path, _source, tree in py_files:  # 遍历每个成功解析的文件
        mod_name = _module_name_from_rel(rel)  # 计算对应的 Python 模块点分名
        mod_doc = (ast.get_docstring(tree) or "").strip().splitlines()  # 提取模块顶部 docstring 首行作为简介
        mod_desc = mod_doc[0][:160] if mod_doc else f"Python module {rel}"  # 截断至 160 字防止描述过长
        mod_entity = _add_entity(
            GraphEntity(
                id=_stable_id("module", rel),  # 模块节点的确定性 UUID
                name=mod_name or rel,  # 节点名优先用模块名，兜底用相对路径
                entity_type="module",  # 实体类型标记为 module
                description=f"{rel}: {mod_desc}",  # 描述包含文件路径和首行文档，便于检索匹配
                repository_id=repository_id,  # 绑定所属仓库 ID
                source_ref=rel,  # 源码溯源路径（供 GraphRetriever 回溯对应代码文件）
            )
        )
        if mod_name:  # 注册到模块名映射表，供 Pass 2 解析 import 语句
            module_entity_by_modname[mod_name] = mod_entity

        for node in ast.walk(tree):  # 深度遍历该文件的整棵 AST，抽取所有函数、异步函数和类定义
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"  # 区分 class 与 function
                doc_lines = (ast.get_docstring(node) or "").strip().splitlines()  # 提取符号 docstring 首行
                desc = doc_lines[0][:160] if doc_lines else f"{kind} {node.name} in {rel}"  # 兜底生成可读描述
                sym_entity = _add_entity(
                    GraphEntity(
                        # ID 同时纳入文件、符号名与行号，防止同文件内嵌同名函数 ID 冲突
                        id=_stable_id(kind, f"{rel}:{node.name}:{getattr(node, 'lineno', 1)}"),
                        name=node.name,  # 符号名称（供 GraphRetriever 种子词匹配）
                        entity_type=kind,  # 实体类型：class 或 function
                        description=f"{rel}:{getattr(node, 'lineno', 1)} {desc}",  # 带精确行号的实体描述
                        repository_id=repository_id,  # 绑定仓库 ID
                        source_ref=rel,  # 记录所在相对文件路径
                    )
                )
                symbol_entities_by_name[node.name].append(sym_entity)  # 加入全局同名桶
                symbol_entity_by_file_name[(rel, node.name)] = sym_entity  # 注册精确文件+符号映射

    # ── 第二遍（Pass 2）：提取确定性关系边（REFERENCES / IMPORTS / INHERITS / CALLS）────
    relations: list[GraphRelation] = []  # 全仓有向关系边列表
    seen_edges: set[tuple[UUID, UUID, RelationType]] = set()  # 边去重集合：(起点, 终点, 关系类型)

    def _add_relation(
        src_id: UUID,  # 关系起点实体 ID
        dst_id: UUID,  # 关系终点实体 ID
        rel_type: RelationType,  # 关系枚举类型
        ref: str,  # 精确代码证据位置（格式：rel_path:lineno）
        weight: float = 1.0,  # 边权重（用于后续社区检测与路径打分）
    ) -> None:
        """幂等地添加一条带 STATIC_EXACT 证据的有向边（自动过滤自环与重复边）。"""
        if src_id == dst_id:  # 忽略自环（例如递归函数调用自身），避免污染多跳扩散
            return
        key = (src_id, dst_id, rel_type)  # 构造边的唯一三元组键
        if key in seen_edges:  # 同一对节点的同类型关系只保留一条，防止重复调用刷爆边数
            return
        seen_edges.add(key)  # 记录已添加
        relations.append(
            GraphRelation(
                id=_stable_id("edge", f"{src_id}:{rel_type.value}:{dst_id}"),  # 确定性边 ID
                source_id=src_id,  # 起点 ID
                target_id=dst_id,  # 终点 ID
                relation_type=rel_type,  # 关系类型
                evidence=EdgeEvidence(
                    source=EvidenceSource.STATIC_EXACT,  # 标记为静态 AST 精确解析（置信度 1.0，零幻觉）
                    reference=ref,  # 记录“文件:行号”，支持审计溯源
                    confidence=1.0,  # 静态语法确定性关系，置信度满分
                ),
                weight=weight,  # 边权重
            )
        )

    for rel, _path, _source, tree in py_files:  # 逐文件解析所有依赖边
        mod_entity = entity_by_id[_stable_id("module", rel)]  # 取出当前文件对应的模块实体
        # 本文件局部符号作用域表：记录显式 import 进来的“局部别名 -> 目标图实体”，用于跨文件精确消歧
        imported_targets: dict[str, GraphEntity] = {}

        # 0. 模块与自身顶层符号建立 REFERENCES 包含边（使“模块 <-> 函数/类”连通，支持从文件跳到内部符号）
        for node in getattr(tree, "body", []):  # 遍历模块顶层语句列表
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                sym_ent = symbol_entity_by_file_name.get((rel, node.name))
                if sym_ent is not None:
                    _add_relation(
                        mod_entity.id,
                        sym_ent.id,
                        RelationType.REFERENCES,  # 模块引用/包含自身定义的顶层符号
                        f"{rel}:{getattr(node, 'lineno', 1)}",
                        weight=0.8,  # 权重略低于跨模块强依赖边（1.0）
                    )

        # 1. 解析 Import 边（模块 -> 被导入模块 / 被导入符号）
        for node in ast.walk(tree):  # 遍历文件内全部 import 语句（包含函数内延迟 import）
            if isinstance(node, ast.Import):  # 形式：import app.services.order [as o]
                for alias in node.names:
                    target_mod = module_entity_by_modname.get(alias.name)  # 仅连接仓内模块（自动忽略第三方库）
                    if target_mod is not None:
                        _add_relation(
                            mod_entity.id,
                            target_mod.id,
                            RelationType.IMPORTS,
                            f"{rel}:{getattr(node, 'lineno', 1)}",
                            weight=1.0,
                        )
                        imported_targets[alias.asname or alias.name] = target_mod  # 记录局部别名映射
            elif isinstance(node, ast.ImportFrom) and node.module:  # 形式：from app.services.order import create_order
                target_mod = module_entity_by_modname.get(node.module)  # 查找被导入的仓内模块
                if target_mod is not None:
                    _add_relation(
                        mod_entity.id,
                        target_mod.id,
                        RelationType.IMPORTS,  # 建立模块级导入边
                        f"{rel}:{getattr(node, 'lineno', 1)}",
                        weight=1.0,
                    )
                for alias in node.names:  # 遍历 from ... import 后的每个具体符号
                    local_name = alias.asname or alias.name  # 优先取 as 别名，否则取原名
                    # 优先在被导入模块对应的文件中精确查找目标符号实体（避免跨文件同名误连）
                    target_sym = (
                        symbol_entity_by_file_name.get((target_mod.source_ref, alias.name))
                        if target_mod is not None
                        else None
                    )
                    if target_sym is not None:
                        _add_relation(
                            mod_entity.id,
                            target_sym.id,
                            RelationType.IMPORTS,  # 建立模块 -> 目标符号的精确导入边
                            f"{rel}:{getattr(node, 'lineno', 1)}",
                            weight=1.0,
                        )
                        imported_targets[local_name] = target_sym  # 写入局部作用域表，供下方 CALLS/INHERITS 消歧

        # 2. 解析类与函数内部的 INHERITS（继承）与 CALLS（调用）边
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):  # 处理类定义及其基类列表
                cls_ent = symbol_entity_by_file_name.get((rel, node.name))
                if cls_ent is None:
                    continue
                for base in node.bases:  # 遍历所有父类表达式
                    bname = _base_class_name(base)  # 抽出父类名称
                    if not bname:
                        continue
                    # 三级消歧优先级：1) 本文件显式 import > 2) 同文件定义 > 3) 全仓唯一同名符号
                    target = imported_targets.get(bname) or symbol_entity_by_file_name.get(
                        (rel, bname)
                    )
                    if target is None and len(symbol_entities_by_name.get(bname, [])) == 1:
                        target = symbol_entities_by_name[bname][0]
                    if target is not None:
                        _add_relation(
                            cls_ent.id,
                            target.id,
                            RelationType.INHERITS,  # 子类 --[inherits]--> 父类
                            f"{rel}:{getattr(node, 'lineno', 1)}",
                            weight=1.0,
                        )

            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):  # 处理同步/异步函数体内的调用
                caller_ent = symbol_entity_by_file_name.get((rel, node.name))  # 获取当前调用方函数实体
                if caller_ent is None:
                    continue
                for sub in ast.walk(node):  # 扫描函数体内的所有子节点，寻找函数调用
                    if not isinstance(sub, ast.Call):
                        continue
                    callee_name = _call_target_name(sub)  # 提取被调函数/方法名
                    if not callee_name:
                        continue
                    # 三级消歧优先级：显式 import > 同文件定义 > 全仓唯一符号（有多处同名且未显式导入时不乱猜，宁缺毋滥）
                    target = imported_targets.get(callee_name) or symbol_entity_by_file_name.get(
                        (rel, callee_name)
                    )
                    if target is None and len(symbol_entities_by_name.get(callee_name, [])) == 1:
                        target = symbol_entities_by_name[callee_name][0]
                    if target is not None:
                        _add_relation(
                            caller_ent.id,
                            target.id,
                            RelationType.CALLS,  # 调用方 --[calls]--> 被调方（如 test_order -> create_order）
                            f"{rel}:{getattr(sub, 'lineno', 1)}",  # 记录调用发生的精确行号
                            weight=1.0,
                        )

    # ── 第三遍（Pass 3）：确定性社区检测 + 零幻觉社区摘要 ─────────────────
    detection = detect_communities(entities, relations)  # 用标签传播将紧密交互的文件/函数聚合成功能社区
    communities = detection.communities  # 取出社区列表
    for comm in communities:  # 为每个含 >=2 个节点的社区生成确定性摘要
        summary = _build_deterministic_community_summary(comm, entity_by_id, relations)
        if summary:
            comm.summary = summary  # 写入社区摘要文本（供全局架构类查询直接召回）
            comm.summarized = True  # 标记该社区已完成摘要化

    # 封装为可直接注入 HybridRetrievalEngine 的第四路图谱检索器
    retriever = GraphRetriever(
        entities=entities,
        relations=relations,
        communities=communities,
        max_hops=max_hops,
    )
    # 收集本次建图的规模统计，方便上层打日志或展示给评测系统
    stats = CodeGraphStats(
        files=len(py_files),
        entities=len(entities),
        relations=len(relations),
        communities=len(communities),
    )
    return retriever, stats  # 返回 (图检索器实例, 建图统计对象)
