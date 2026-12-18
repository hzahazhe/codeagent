"""
GraphRAG 子系统 ────────────────────────────────────────────────

受控的图增强检索（GraphRAG），用于回答传统 RAG 答不好的
**全局性、跨模块问题**（例如"整个支付流程涉及哪些模块、它们怎么协作"）。

与设计文档 §17.5 的边界一致：

- **不做**跨领域本体、开放式关系类型、无证据自动推理、全局社区发现
  （这是"暂不做复杂知识图谱"的明确排除项）；
- **做**从**已验证记忆/带证据文档**受控抽取实体与关系，用 PostgreSQL
  邻接表存储，最多两跳遍历（不引入 Neo4j）。

四个核心组件：

1. `models.py`       —— 实体/关系/证据的领域数据模型（纯 Python）
2. `extractor.py`    —— 受控实体关系抽取器（LLM 抽取回调注入，带证据）
3. `community.py`    —— 确定性社区检测 + 社区摘要（LLM 摘要回调注入）
4. `retriever.py`    —— 实体定位 + 最多两跳 BFS 遍历

关键红线（与进化引擎一致）：
- 关系必须有证据标记（evidence），不能凭空推断；
- 抽取结果必须过置信度阈值，低置信度不落库；
- 社区摘要只描述"图上真实存在的边"，不添加图上没有的推断。

面试备考要点（包入口 Facade 模式）：
- 本文件作为 `repoforge_core.graphrag` 包的统一公共 API 入口（门面层），
  调用方无需关心内部子模块拆分，直接 `from repoforge_core.graphrag import ...` 即可。
- 显式维护 `__all__` 可以明确对外契约、防止 `import *` 泄露内部实现细节，
  同时避免静态检查工具（如 ruff F401）把再导出（re-export）误判为未使用导入。
"""

# ── 1. 代码图构建组件：从代码符号与依赖边确定性地构建知识图谱 ──────
from repoforge_core.graphrag.code_graph import (
    CodeGraphStats,  # 代码构图统计数据模型（记录生成的实体数、关系数、社区数等）
    build_code_graph,  # 核心构图函数：把代码索引器产出的 Symbol / SymbolEdge 转化为图节点与边
)

# ── 2. 社区检测与摘要组件：支撑 GraphRAG 的"全局视图"问答能力 ───────
from repoforge_core.graphrag.community import (
    CommunityDetectionResult,  # 社区检测结果封装（包含社区列表与标签传播迭代轮数）
    CommunitySummarizer,  # 社区摘要器（通过依赖注入 LLM 回调为高重要度社区生成总结）
    detect_communities,  # 确定性社区检测算法（简化 Louvain / 标签传播，保证可复现与可单测）
)

# ── 3. 受控抽取组件：从文档/记忆中带证据、带置信度阈值地抽取图谱 ────
from repoforge_core.graphrag.extractor import (
    ControlledExtractor,  # 受控实体关系抽取器（过滤低置信度与无证据关系，防模型幻觉污染图谱）
    ExtractionConfig,  # 抽取配置参数（如最低置信度阈值、允许的实体/关系类型白名单）
    ExtractResult,  # 单次抽取结果封装（包含实体列表、关系列表及被过滤的统计信息）
    deduplicate_entities,  # 实体去重/归一化工具函数（合并同名或等价实体，避免图谱碎片化）
    deduplicate_relations,  # 关系去重工具函数（合并重复三元组并保留或聚合证据）
)

# ── 4. 领域数据模型：纯 Python 定义，不耦合数据库 ORM 或特定图库 ────
from repoforge_core.graphrag.models import (
    EdgeEvidence,  # 边证据模型（记录每条关系出自哪份文档/代码及原文片段，满足可追溯红线）
    EvidenceSource,  # 证据来源枚举（区分代码索引、文档、已验证记忆等来源）
    GraphCommunity,  # 社区领域模型（包含成员实体 ID 集合、重要度、摘要文本与摘要标记）
    GraphEntity,  # 图实体（节点）模型（名称、类型、描述、来源引用等）
    GraphRelation,  # 图关系（边）模型（起点、终点、关系类型、权重与证据列表）
    RelationType,  # 受控关系类型枚举（限定封闭的关系词表，避免开放式抽取产生噪声）
)

# ── 5. 图检索组件：负责实体定位与受控多跳（最多两跳）BFS 扩展 ──────
from repoforge_core.graphrag.retriever import (
    GraphHit,  # 单条图召回命中结果（关联实体与相关性得分，后续会转为 RetrievalHit 参与 RRF）
    GraphRetrievalResult,  # 图检索完整返回（包含命中实体列表、扩展关系及命中的社区摘要）
    GraphRetriever,  # 图检索器核心类（执行实体匹配 + 最多两跳 BFS 邻居扩展，控制延迟与噪声）
)

# 显式声明本包对外暴露的公开符号列表（Public API 白名单）
# 这样既能配合静态分析识别合法的 re-export，也清晰划定了子系统的对外边界
__all__ = [
    # 领域模型（models.py）
    "EdgeEvidence",  # 关系证据
    "EvidenceSource",  # 证据来源枚举
    "GraphCommunity",  # 社区节点集合与摘要
    "GraphEntity",  # 图实体节点
    "GraphRelation",  # 图关系有向边
    "RelationType",  # 受控关系类型枚举
    # 受控抽取与去重（extractor.py）
    "ControlledExtractor",  # 受控抽取器
    "ExtractionConfig",  # 抽取配置
    "ExtractResult",  # 抽取结果
    "deduplicate_entities",  # 实体去重函数
    "deduplicate_relations",  # 关系去重函数
    # 社区检测与摘要（community.py）
    "CommunityDetectionResult",  # 社区检测输出
    "CommunitySummarizer",  # 社区摘要生成器
    "detect_communities",  # 标签传播社区检测函数
    # 图检索（retriever.py）
    "GraphHit",  # 图实体命中项
    "GraphRetrievalResult",  # 图检索汇总结果
    "GraphRetriever",  # 图检索器
    # 代码图构建（code_graph.py）
    "CodeGraphStats",  # 代码构图统计
    "build_code_graph",  # 代码构图入口函数
]
