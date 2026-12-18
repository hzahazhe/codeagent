from __future__ import annotations  # 延迟求值类型注解

from collections.abc import Awaitable, Callable  # 引入异步可等待对象与可调用对象类型
from dataclasses import dataclass, field  # 引入 dataclass 工具
from uuid import UUID, uuid4  # 引入 UUID 工具

from repoforge_core.graphrag.models import (  # 导入领域数据模型
    EdgeEvidence,
    EvidenceSource,
    GraphEntity,
    GraphRelation,
    RelationType,
)

# 定义异步抽取回调的类型别名：接收 (文本, 证据来源, 引用标识)，异步返回 (实体列表, 关系列表)
ExtractCallback = Callable[
    [str, EvidenceSource, str],
    Awaitable[tuple[list[GraphEntity], list[GraphRelation]]],
]


@dataclass
class ExtractResult:  # 封装单次抽取的输出及过滤统计指标
    entities: list[GraphEntity] = field(default_factory=list)  # 通过校验的实体列表
    relations: list[GraphRelation] = field(default_factory=list)  # 通过校验的关系列表
    dropped_low_confidence: int = 0  # 因置信度低于阈值被丢弃的关系计数
    dropped_no_evidence: int = 0  # 因缺少证据引用或悬空边被丢弃的关系计数


@dataclass
class ExtractionConfig:  # 抽取器的过滤配置参数
    min_confidence: float = 0.6  # 最低关系置信度配置（预留/整体阈值）
    min_evidence_confidence: float = 0.5  # 最低证据置信度阈值，低于此值的边会被丢弃
    require_reference: bool = True  # 是否强制要求每条边必须有非空 reference


class ControlledExtractor:  # 受控实体关系抽取器主类
    def __init__(
        self,
        extract_callback: ExtractCallback | None = None,  # 注入的 LLM 抽取回调函数，可为空便于无模型环境测试
        config: ExtractionConfig | None = None,  # 抽取配置对象，可为空
    ) -> None:
        self._extract_callback = extract_callback  # 保存抽取回调
        self._config = config or ExtractionConfig()  # 若未传配置则使用默认配置

    async def extract(  # 异步执行完整的受控抽取流程
        self,
        text: str,  # 待抽取的原始文本
        source: EvidenceSource,  # 文本对应的证据来源类型
        reference: str,  # 文本对应的具体引用标识
    ) -> ExtractResult:
        if not text.strip() or self._extract_callback is None:  # 文本为空或未注入回调时
            return ExtractResult()  # 安全返回空结果，不抛异常

        entities, relations = await self._extract_callback(text, source, reference)  # 调用外部 LLM 回调抽取原始候选

        normalized = self._normalize_relations(relations, source, reference)  # 补全缺失的证据来源与引用

        return self._validate_and_filter(entities, normalized)  # 执行证据校验、置信度过滤和悬空边检查

    def _normalize_relations(  # 归一化关系列表，确保每条边都带有合理的默认证据
        self,
        relations: list[GraphRelation],  # 原始候选关系列表
        source: EvidenceSource,  # 调用方传入的默认证据来源
        reference: str,  # 调用方传入的默认证据引用
    ) -> list[GraphRelation]:
        out: list[GraphRelation] = []  # 存放归一化后的关系
        for rel in relations:  # 遍历每条候选关系
            ev = rel.evidence  # 取出当前边的证据对象
            if not ev.reference and reference:  # 如果边缺少引用，但调用方提供了引用
                ev = EdgeEvidence(  # 构造新证据对象补全引用
                    source=ev.source if ev.source != EvidenceSource.STATIC_EXACT else source,  # 若原来源是静态精确占位则替换为传入来源
                    reference=reference,  # 填入调用方引用
                    confidence=ev.confidence,  # 保留原有置信度
                )
            if ev.source == EvidenceSource.STATIC_EXACT and source != EvidenceSource.STATIC_EXACT:  # 若来源仍为默认静态标记且与调用方不一致
                ev = EdgeEvidence(  # 修正证据来源为调用方传入的 source
                    source=source, reference=ev.reference or reference, confidence=ev.confidence
                )
            rel.evidence = ev  # 将归一化后的证据写回关系对象
            out.append(rel)  # 加入输出列表
        return out  # 返回归一化后的关系列表

    def _validate_and_filter(  # 校验并过滤不合格的关系边
        self,
        entities: list[GraphEntity],  # 抽取出的实体列表
        relations: list[GraphRelation],  # 归一化后的关系列表
    ) -> ExtractResult:
        entity_ids = {e.id for e in entities}  # 收集所有合法实体的 ID 集合，用于 O(1) 查找
        result = ExtractResult(entities=list(entities))  # 初始化结果对象，拷贝实体列表

        for rel in relations:  # 遍历每条关系进行三道校验
            ev = rel.evidence  # 获取关系证据
            if self._config.require_reference and not ev.reference:  # 校验 1：要求有引用但实际为空
                result.dropped_no_evidence += 1  # 记录缺证据丢弃数
                continue  # 跳过该边
            if ev.confidence < self._config.min_evidence_confidence:  # 校验 2：证据置信度低于阈值
                result.dropped_low_confidence += 1  # 记录低置信度丢弃数
                continue  # 跳过该边
            if rel.source_id not in entity_ids or rel.target_id not in entity_ids:  # 校验 3：起点或终点不在实体列表中（悬空边）
                result.dropped_no_evidence += 1  # 计入无效丢弃数
                continue  # 跳过该边
            result.relations.append(rel)  # 通过全部校验，保留该关系

        return result  # 返回过滤后的最终结果


def deduplicate_entities(  # 实体去重工具函数
    entities: list[GraphEntity],  # 待去重的实体列表
) -> list[GraphEntity]:
    seen: dict[tuple[str, str], GraphEntity] = {}  # 用 (实体名, 实体类型) 作为唯一键缓存已见实体
    for e in entities:  # 遍历所有实体
        key = (e.name, e.entity_type)  # 构造去重键
        if key not in seen:  # 首次遇到该实体
            seen[key] = e  # 直接存入字典
        else:  # 遇到重复实体，执行合并
            existing = seen[key]  # 取出已存在的实体
            if e.description and not existing.description:  # 若已有实体无描述而新实体有描述
                existing.description = e.description  # 补全描述信息
            if e.source_ref and e.source_ref not in existing.source_ref:  # 若新实体有未记录的来源引用
                existing.source_ref = f"{existing.source_ref};{e.source_ref}"  # 用分号拼接合并来源引用
    return list(seen.values())  # 返回去重合并后的实体列表


def deduplicate_relations(  # 关系去重工具函数
    relations: list[GraphRelation],  # 待去重的关系列表
) -> list[GraphRelation]:
    seen: dict[tuple[UUID, UUID, RelationType], GraphRelation] = {}  # 用 (起点, 终点, 关系类型) 作为唯一键
    for rel in relations:  # 遍历所有关系
        key = (rel.source_id, rel.target_id, rel.relation_type)  # 构造去重键
        existing = seen.get(key)  # 查找是否已有相同关系
        if existing is None or rel.evidence.confidence > existing.evidence.confidence:  # 不存在，或新边的证据置信度更高
            seen[key] = rel  # 写入或替换为置信度更高的边
    return list(seen.values())  # 返回去重后的关系列表


def new_entity(  # 便捷构造实体的工厂函数
    name: str, entity_type: str, description: str = "", source_ref: str = ""
) -> GraphEntity:
    return GraphEntity(  # 返回自动分配 UUID 的 GraphEntity 实例
        id=uuid4(),
        name=name,
        entity_type=entity_type,
        description=description,
        source_ref=source_ref,
    )
