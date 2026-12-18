from __future__ import annotations  # 延迟求值类型注解

from collections import defaultdict, deque  # 引入默认字典和双端队列（用于 BFS）
from dataclasses import dataclass, field  # 引入 dataclass 工具
from uuid import UUID  # 引入 UUID 类型

from repoforge_core.graphrag.models import (  # 导入图谱领域模型
    GraphCommunity,
    GraphEntity,
    GraphRelation,
)


@dataclass
class GraphHit:  # 单次实体命中记录
    entity: GraphEntity  # 命中的实体对象
    score: float = 1.0  # 命中相关度分数（0~1）
    hops: int = 0  # 距离种子实体的跳数（0 表示直接命中）


@dataclass
class GraphRetrievalResult:  # 图检索的完整返回结构
    entities: list[GraphHit] = field(default_factory=list)  # 命中的实体列表（含种子及扩展邻居）
    relations: list[GraphRelation] = field(default_factory=list)  # 遍历过程中经过的关系边列表
    community_summaries: list[str] = field(default_factory=list)  # 命中实体所属社区的摘要列表

    def to_context_text(self, max_entities: int = 20) -> str:  # 将检索结果格式化为可供 Agent 阅读的上下文文本
        lines: list[str] = []  # 存放逐行拼接的文本

        if self.entities:  # 如果有命中实体
            lines.append("【图检索命中的实体】")  # 添加实体区块标题
            for hit in self.entities[:max_entities]:  # 最多展示 max_entities 个实体
                desc = f" —— {hit.entity.description}" if hit.entity.description else ""  # 有描述则拼接破折号和描述
                lines.append(  # 格式化实体名、类型、跳数和描述
                    f"- {hit.entity.name}（{hit.entity.entity_type}，跳数{hit.hops}）{desc}"
                )

        if self.relations:  # 如果有命中关系
            lines.append("【实体间关系（带证据）】")  # 添加关系区块标题
            name_of = {e.entity.id: e.entity.name for e in self.entities}  # 建立实体 ID 到名称的映射，方便展示
            for rel in self.relations[:max_entities]:  # 最多展示 max_entities 条关系
                src = name_of.get(rel.source_id, "?")  # 查找起点名称，找不到则显示 "?"
                dst = name_of.get(rel.target_id, "?")  # 查找终点名称，找不到则显示 "?"
                ev = rel.evidence  # 取出关系证据
                lines.append(  # 格式化有向边、关系类型、证据来源和置信度
                    f"- {src} --[{rel.relation_type.value}]--> {dst}"
                    f"（证据:{ev.source.value}，置信度{ev.confidence:.2f}）"
                )

        if self.community_summaries:  # 如果有召回的社区摘要
            lines.append("【相关社区摘要】")  # 添加社区摘要区块标题
            for i, s in enumerate(self.community_summaries, start=1):  # 从 1 开始编号遍历摘要
                lines.append(f"社区{i}: {s}")  # 拼接社区摘要行

        return "\n".join(lines)  # 用换行符拼成最终字符串返回


class GraphRetriever:  # 图遍历检索器主类
    def __init__(
        self,
        entities: list[GraphEntity] | None = None,  # 构造时可预置的实体列表
        relations: list[GraphRelation] | None = None,  # 构造时可预置的关系列表
        communities: list[GraphCommunity] | None = None,  # 构造时可预置的社区列表
        max_hops: int = 2,  # BFS 最大遍历跳数，默认最多两跳
    ) -> None:
        self.entities: list[GraphEntity] = entities or []  # 保存实体列表，空则初始化为空列表
        self.relations: list[GraphRelation] = relations or []  # 保存关系列表
        self.communities: list[GraphCommunity] = communities or []  # 保存社区列表
        self.max_hops = max_hops  # 保存最大跳数限制

    def _locate_entities(  # 第一步：根据查询文本定位初始种子实体
        self,
        query: str,  # 用户查询字符串
        entities: list[GraphEntity],  # 候选实体列表
        top_k: int = 5,  # 最多返回的种子实体数量
    ) -> list[GraphHit]:
        import re

        q = query.lower()  # 查询转小写，做大小写不敏感匹配
        hits: list[GraphHit] = []  # 收集初步命中的实体
        for entity in entities:  # 遍历所有候选实体
            name = entity.name.lower()  # 实体名转小写
            if not name:  # 实体名为空则跳过
                continue
            # 纯 ASCII 标识符需按词边界匹配，避免 "app" 误命中 "apply_discount"；
            # 中文实体名无空格分词，保留子串精确匹配。
            is_ascii_ident = bool(re.fullmatch(r"[a-z0-9_.]+", name))
            exact_hit = (
                bool(re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", q))
                if is_ascii_ident
                else (name in q)
            )
            if exact_hit:
                hits.append(GraphHit(entity=entity, score=1.0, hops=0))
            elif entity.entity_type in ("function", "class", "module") and _token_overlap(name, q):
                hits.append(GraphHit(entity=entity, score=0.6, hops=0))

        seen: dict[UUID, GraphHit] = {}  # 用于按实体 ID 去重
        for hit in sorted(hits, key=lambda h: h.score, reverse=True):  # 按分数降序遍历，保证保留最高分
            if hit.entity.id not in seen:  # 首次出现该实体
                seen[hit.entity.id] = hit  # 写入去重字典
        return list(seen.values())[:top_k]  # 截断返回前 top_k 个种子实体

    def retrieve(  # 执行完整的图检索流程
        self,
        query: str,  # 查询文本
        entities: list[GraphEntity] | None = None,  # 可选：临时覆盖实体列表
        relations: list[GraphRelation] | None = None,  # 可选：临时覆盖关系列表
        communities: list[GraphCommunity] | None = None,  # 可选：临时覆盖社区列表
        top_k: int = 5,  # 种子实体上限
    ) -> GraphRetrievalResult:
        entities = entities if entities is not None else self.entities  # 优先使用调用时传入的实体
        relations = relations if relations is not None else self.relations  # 优先使用调用时传入的关系
        communities = communities if communities is not None else self.communities  # 优先使用调用时传入的社区

        seeds = self._locate_entities(query, entities, top_k=top_k)  # 定位种子实体
        if not seeds:  # 未命中任何实体
            return GraphRetrievalResult()  # 直接返回空检索结果

        adjacency: dict[UUID, list[tuple[UUID, GraphRelation]]] = defaultdict(list)  # 构建双向邻接表（存邻居 ID 和对应边对象）
        for rel in relations:  # 遍历所有关系边
            adjacency[rel.source_id].append((rel.target_id, rel))  # 记录出边方向
            adjacency[rel.target_id].append((rel.source_id, rel))  # 记录入边方向（BFS 双向扩散）

        entity_by_id = {e.id: e for e in entities}  # 建立实体 ID 到实体对象的快速索引
        visited: dict[UUID, int] = {}  # 记录已访问的实体 ID 及其最短跳数
        collected_relations: dict[UUID, GraphRelation] = {}  # 记录遍历经过的关系边（按边 ID 去重）

        queue: deque[tuple[UUID, int]] = deque()  # 初始化 BFS 队列，元素为 (实体 ID, 当前跳数)
        for seed in seeds:  # 将所有种子实体入队
            queue.append((seed.entity.id, 0))  # 种子跳数为 0
            visited[seed.entity.id] = 0  # 标记为已访问

        while queue:  # BFS 主循环
            current, hops = queue.popleft()  # 弹出队首节点及当前跳数
            if hops >= self.max_hops:  # 已达到最大跳数限制
                continue  # 不再向外扩展
            for nxt, rel in adjacency.get(current, []):  # 遍历当前节点的所有相邻边
                if rel.id not in collected_relations:  # 若该边尚未收集
                    collected_relations[rel.id] = rel  # 收集该边
                if nxt not in visited:  # 若邻居节点尚未访问
                    visited[nxt] = hops + 1  # 记录邻居的最短跳数
                    queue.append((nxt, hops + 1))  # 邻居入队等待下一层扩展

        result_entities: list[GraphHit] = []  # 组装最终命中的实体列表
        for eid, hops in visited.items():  # 遍历所有访问到的节点
            entity = entity_by_id.get(eid)  # 查找实体对象
            if entity is None:  # 防御性检查：跳过不存在的悬空 ID
                continue
            score = 1.0 if hops == 0 else max(0.3, 1.0 - 0.3 * hops)  # 按跳数衰减分数（0跳1.0，1跳0.7，2跳0.4，保底0.3）
            result_entities.append(GraphHit(entity=entity, score=score, hops=hops))  # 封装为 GraphHit

        result_entities.sort(key=lambda h: (h.hops, -h.score))  # 按跳数升序、分数降序排列

        summaries: list[str] = []  # 收集相关社区摘要
        if communities:  # 如果提供了社区数据
            hit_ids = set(visited)  # 所有命中实体的 ID 集合
            for community in communities:  # 遍历所有社区
                if community.summarized and community.summary and community.entity_ids & hit_ids:  # 社区已摘要、内容非空且与命中实体有交集
                    summaries.append(community.summary)  # 召回该社区摘要

        return GraphRetrievalResult(  # 返回完整检索结果
            entities=result_entities,
            relations=list(collected_relations.values()),
            community_summaries=summaries,
        )


def _token_overlap(name: str, query: str) -> bool:
    """判断实体名切分后的独立词元是否出现在查询词元集合中（防短前缀误匹配）。"""
    import re

    name_tokens = {t for t in re.split(r"[^a-z0-9_]+", name) if len(t) >= 3}
    # 同时切分下划线部分，但要求与 query 的独立词元严格相等，避免 "app" 误命中 "apply"
    query_tokens = set(re.findall(r"[a-z0-9_]+", query))
    for tok in list(query_tokens):
        for part in tok.split("_"):
            if len(part) >= 3:
                query_tokens.add(part)
    for tok in list(name_tokens):
        for part in tok.split("_"):
            if len(part) >= 3:
                name_tokens.add(part)
    return bool(name_tokens & query_tokens)
