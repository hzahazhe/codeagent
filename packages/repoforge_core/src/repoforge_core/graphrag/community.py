"""
社区检测与社区摘要 ────────────────────────────────────────────

GraphRAG 的"全局问答"能力来自两件事：

1. **社区检测**：把关系紧密的实体聚成簇（社区），这是图上的"局部模块"。
2. **社区摘要**：给每个社区用 LLM 写一段总结，让 Agent 不用遍历整张图，
   直接读摘要就能理解"这个模块在干什么、和其它模块什么关系"。

设计要点（守红线）：
- 社区检测用**确定性算法**（简化的 Louvain / 标签传播），不依赖 LLM，
  保证结果可复现、可测试；
- 社区摘要**只描述图上真实存在的边**，不添加图上没有的推断；
- 摘要生成通过回调注入，本模块可脱离 LLM 单独测试。

简化 Louvain 说明：
  真正 Louvain 用模块度（modularity）优化，这里是"标签传播"的等价实现——
  每个节点初始自己是社区，迭代地把节点归到"邻居中最多边"的社区，直到稳定。
  复杂度 O(边数 * 迭代次数)，对小到中规模图足够快。
"""

# 启用 PEP 563 延迟类型求值，避免注解在模块导入期做不必要求值
from __future__ import annotations

from collections import defaultdict  # 带默认值的字典，用于简洁地构建邻接表、频次计数器和分组聚合
from collections.abc import Awaitable, Callable  # 异步回调函数类型标注（依赖注入核心抽象）
from dataclasses import dataclass, field  # 数据类定义工具，field(default_factory=...) 避免可变默认值共享
from uuid import UUID, uuid4  # 实体 ID 类型与生成新社区唯一标识符的函数

# 引入 GraphRAG 领域模型：社区、实体、关系
from repoforge_core.graphrag.models import GraphCommunity, GraphEntity, GraphRelation

# 摘要回调：接收社区实体列表 + 关系列表，返回摘要文本
# 设计意义：依赖倒置（DIP）——社区摘要模块不直接 import 任何 LLM SDK，方便单测用 mock 替换或切换模型
SummarizeCallback = Callable[
    [list[GraphEntity], list[GraphRelation]],
    Awaitable[str],
]


@dataclass  # 封装社区检测的产出结果与算法收敛统计
class CommunityDetectionResult:
    """社区检测结果。"""

    # 检测出的所有社区列表（已按重要度降序排列）
    communities: list[GraphCommunity] = field(default_factory=list)
    # 迭代次数（标签传播轮数），便于监控收敛速度与测试断言
    iterations: int = 0


def detect_communities(
    entities: list[GraphEntity],  # 图中的所有实体节点列表
    relations: list[GraphRelation],  # 图中的所有关系边列表
    max_iterations: int = 10,  # 标签传播最大迭代轮数，防止环状振荡导致死循环
) -> CommunityDetectionResult:
    """
    用标签传播检测社区（简化 Louvain）。

    算法：
    1. 每个实体初始独立成一个社区；
    2. 迭代：对每个实体，看它的邻居（有边相连的实体）分别属于哪个社区，
       选"邻居数量最多"的那个社区加入；
    3. 直到社区划分不再变化，或达到 max_iterations。

    返回的社区只包含至少 1 个实体；孤立实体（无边）各自成社区，
    但 importance 为 0，摘要阶段可以跳过它们。
    """
    # 边界保护：空图直接返回空结果，迭代次数为 0
    if not entities:
        return CommunityDetectionResult(communities=[], iterations=0)

    # 建邻接表（无向，社区检测只看"有没有边"不看方向）
    # 为什么转为无向图？因为模块内聚性看的是实体间的耦合紧密程度，无论 A 调 B 还是 B 调 A 都属于同一簇
    adjacency: dict[UUID, list[UUID]] = defaultdict(list)
    for rel in relations:
        # 双向挂接端点，构成无向图的邻接表表示
        adjacency[rel.source_id].append(rel.target_id)
        adjacency[rel.target_id].append(rel.source_id)

    # 初始：每个实体自己一个社区（用实体 index 表示社区标签）
    # 建立 UUID -> 数组下标的映射，使后续标签读写是 O(1) 列表索引，且标签本身天然具有确定性整数序
    entity_index = {e.id: i for i, e in enumerate(entities)}
    # 初始时节点 i 的社区标签就是 i（共 N 个独立社区）
    labels = list(range(len(entities)))

    # 记录实际执行的标签传播轮数
    iterations = 0
    # 最多迭代 max_iterations 轮，提前收敛时通过 break 退出
    for _ in range(max_iterations):
        iterations += 1
        # 标记本轮是否有任意节点的社区标签发生变化（用于判断收敛）
        changed = False

        # 按"当前标签"的顺序遍历，避免依赖节点顺序
        # 同步/异步更新说明：此处采用原地异步更新（Gauss-Seidel 风格），同一轮内后遍历的节点会立即看到前面节点的最新标签，通常收敛更快
        for i, entity in enumerate(entities):
            # 统计邻居的社区标签分布：key=邻居的社区标签, value=属于该社区的邻居数（多重边会累加，等价于按边数投票）
            neighbor_labels: dict[int, int] = defaultdict(int)
            for nb in adjacency[entity.id]:
                # 查表获取邻居在 entities 中的下标（若关系指向外部悬空 UUID，则忽略）
                nb_idx = entity_index.get(nb)
                if nb_idx is not None:
                    neighbor_labels[labels[nb_idx]] += 1

            # 孤立节点没有任何有效邻居，直接保持自身标签不动
            if not neighbor_labels:
                continue

            # 选邻居最多的社区（Python dict 保持插入顺序，同票时行为确定、可复现）
            best_label = max(neighbor_labels, key=lambda lbl: neighbor_labels[lbl])
            # 若最优社区标签不同于当前标签，则迁入新社区并置位 changed
            if best_label != labels[i]:
                labels[i] = best_label
                changed = True

        # 整轮没有任何节点变更标签，说明社区划分已达到稳定不动点，提前结束迭代
        if not changed:
            break

    # 按社区标签聚合实体：把最终拥有相同标签的实体归入同一个列表
    groups: dict[int, list[GraphEntity]] = defaultdict(list)
    for i, entity in enumerate(entities):
        groups[labels[i]].append(entity)

    # 计算社区重要度 = 内部边权重之和（简单度量）
    # 业务含义：社区内部实体之间的联系越密集、边权重越高，说明它越可能是核心业务子系统，摘要优先级越高
    internal_weight: dict[int, float] = defaultdict(float)
    for rel in relations:
        # 取出关系两端实体对应的下标
        si = entity_index.get(rel.source_id)
        ti = entity_index.get(rel.target_id)
        # 只有当起点和终点都存在于本图且落在同一个社区（labels[si] == labels[ti]）时，才算社区内部边
        if si is not None and ti is not None and labels[si] == labels[ti]:
            internal_weight[labels[si]] += rel.weight

    # 将每个分组构造成领域对象 GraphCommunity
    communities: list[GraphCommunity] = []
    for label, members in groups.items():
        communities.append(
            GraphCommunity(
                id=uuid4(),  # 为每个社区分配全局唯一 UUID
                entity_ids={e.id for e in members},  # 社区包含的实体 ID 集合（set 便于 O(1) 成员判定）
                importance=round(internal_weight.get(label, 0.0), 4),  # 保留 4 位小数避免浮点尾数噪点；孤立点为 0.0
            )
        )

    # 按重要度降序（重要的社区排前面），方便后续摘要器优先处理核心模块，也便于截断 top-K 展示
    communities.sort(key=lambda c: c.importance, reverse=True)
    # 返回社区列表与实际收敛迭代次数
    return CommunityDetectionResult(communities=communities, iterations=iterations)


@dataclass  # 保留 dataclass 标记（实际构造逻辑由显式 __init__ 接管）
class CommunitySummarizer:
    """
    社区摘要器——给每个社区生成一段总结。

    摘要回调注入（LLM），本模块负责：
    - 按社区重要度排序，优先摘要重要社区；
    - 跳过孤立实体社区（importance == 0 且只有 1 个成员）；
    - 只传入社区内的实体和内部边，保证摘要只描述真实存在的边。
    """

    def __init__(
        self,
        summarize_callback: SummarizeCallback | None = None,  # 外部注入的异步 LLM 摘要回调；None 表示跳过生成
        min_members: int = 2,  # 触发摘要的最少成员数阈值（默认至少 2 个实体，跳过孤立节点省 token）
    ) -> None:
        # 保存摘要回调函数（可为 None，便于离线/无模型环境降级）
        self._summarize_callback = summarize_callback
        # 保存最小成员数门槛
        self._min_members = min_members

    def _internal_relations(
        self,
        community: GraphCommunity,  # 目标社区
        all_relations: list[GraphRelation],  # 全图所有关系边
    ) -> list[GraphRelation]:
        """只取社区内部的边。"""
        # 红线保障：只喂给 LLM 两端都在该社区内的真实边，防止跨社区无关边引发幻觉或信息泄露
        return [
            rel
            for rel in all_relations
            if rel.source_id in community.entity_ids and rel.target_id in community.entity_ids
        ]

    def _members(
        self,
        community: GraphCommunity,  # 目标社区
        all_entities: list[GraphEntity],  # 全图所有实体节点
    ) -> list[GraphEntity]:
        # 从全量实体中筛出属于当前社区的实体对象列表（利用 community.entity_ids 的 set 做 O(1) 查找）
        return [e for e in all_entities if e.id in community.entity_ids]

    async def summarize(
        self,
        communities: list[GraphCommunity],  # 待摘要的社区列表（通常已按 importance 降序）
        entities: list[GraphEntity],  # 全图实体列表
        relations: list[GraphRelation],  # 全图关系列表
    ) -> list[GraphCommunity]:
        """
        为每个符合条件的社区生成摘要。

        - 成员数 < min_members 的社区跳过（孤立节点不值得摘要）；
        - 没有注入摘要回调时，社区 summary 留空（summarized=False）。
        """
        # 顺序遍历各社区并就地填充 summary 字段
        for community in communities:
            # 提取该社区的完整实体对象列表
            members = self._members(community, entities)
            # 过滤成员数不足的小社区/孤立节点，避免浪费 LLM 调用成本且产出无意义摘要
            if len(members) < self._min_members:
                continue

            # 未注入 LLM 摘要回调时优雅降级：跳过调用，保留 summarized=False 的初始状态
            if self._summarize_callback is None:
                continue

            # 仅筛选该社区内部真实存在的边，严格落实"只描述图上真实边"的防幻觉原则
            internal = self._internal_relations(community, relations)
            # 异步调用外部注入的摘要器（通常是 LLM Prompt 封装）生成自然语言总结
            summary = await self._summarize_callback(members, internal)
            # 将生成的摘要写回社区对象
            community.summary = summary
            # 标记该社区已完成摘要，供后续检索与增量跳过使用
            community.summarized = True

        # 返回已更新摘要状态的社区列表（便于链式调用）
        return communities
