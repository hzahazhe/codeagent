from __future__ import annotations  # 延迟求值类型注解，允许前向引用及新式联合类型语法

from dataclasses import dataclass, field  # 引入 dataclass 装饰器和默认工厂函数 field
from enum import StrEnum  # 引入字符串枚举基类（成员本身即是 str）
from uuid import UUID, uuid4  # 引入 UUID 类型及随机生成 UUID v4 的函数


class EvidenceSource(StrEnum):  # 定义证据来源枚举，限制边的来源只能是以下受控值
    STATIC_EXACT = "static_exact"  # 静态语法精确提取（如 Tree-sitter 解析出的调用关系）
    STATIC_INFERRED = "static_inferred"  # 静态分析推断出的关系
    RUNTIME_OBSERVED = "runtime_observed"  # 运行时或测试执行期间观察到的关系
    MEMORY_VERIFIED = "memory_verified"  # 来自已验证（promoted）的长期记忆
    DOCUMENT_CITED = "document_cited"  # 来自带明确引用的文档块


class RelationType(StrEnum):  # 定义受控的关系类型枚举，避免开放式抽取产生杂乱边类型
    CALLS = "calls"  # 调用关系：A 调用 B
    IMPORTS = "imports"  # 导入关系：A 导入 B
    DEPENDS_ON = "depends_on"  # 依赖关系：A 依赖 B（模块级）
    INHERITS = "inherits"  # 继承关系：A 继承 B
    REFERENCES = "references"  # 引用关系：A 引用 B
    RELATED_TO = "related_to"  # 语义弱关联（兜底类型，但仍需带证据）


@dataclass  # 自动生成 __init__、__repr__、__eq__ 等方法
class EdgeEvidence:  # 描述一条关系边的证据信息
    source: EvidenceSource  # 证据来源类型（枚举值）
    reference: str  # 具体证据引用标识（如记忆 ID 或 "document:path:line"）
    confidence: float = 0.8  # 证据置信度（0~1），默认 0.8

    def to_dict(self) -> dict[str, object]:  # 序列化方法，将证据对象转为字典便于存储或传输
        return {
            "source": self.source.value,  # 取出枚举对应的字符串值
            "reference": self.reference,  # 保留引用字符串
            "confidence": round(self.confidence, 4),  # 置信度保留 4 位小数
        }


@dataclass
class GraphEntity:  # 图谱节点（实体）数据模型
    id: UUID = field(default_factory=uuid4)  # 实体唯一 ID，每次实例化自动生成新 UUID
    name: str = ""  # 实体名称（如函数名、类名、模块名或概念名）
    entity_type: str = "concept"  # 实体类型，默认为概念（也可是 function/class/module 等）
    description: str = ""  # 实体描述文本（可选）
    repository_id: UUID | None = None  # 所属代码仓库或作用域 ID，可为空
    source_ref: str = ""  # 产生该实体的来源引用


@dataclass
class GraphRelation:  # 图谱有向边（关系）数据模型
    id: UUID = field(default_factory=uuid4)  # 关系唯一 ID
    source_id: UUID = field(default_factory=uuid4)  # 起点实体 ID
    target_id: UUID = field(default_factory=uuid4)  # 终点实体 ID
    relation_type: RelationType = RelationType.RELATED_TO  # 关系类型，默认为语义相关
    evidence: EdgeEvidence = field(  # 关系证据字段，默认构造一个无引用的已验证记忆证据占位
        default_factory=lambda: EdgeEvidence(source=EvidenceSource.MEMORY_VERIFIED, reference="")
    )
    weight: float = 1.0  # 边的权重（0~1），用于后续社区重要度计算与排序


@dataclass
class GraphCommunity:  # 社区（紧密相连的实体簇）数据模型
    id: UUID = field(default_factory=uuid4)  # 社区唯一 ID
    entity_ids: set[UUID] = field(default_factory=set)  # 属于该社区的实体 ID 集合（自动去重）
    summary: str = ""  # 由 LLM 生成的社区摘要文本
    importance: float = 0.0  # 社区重要度评分（基于内部边权重之和）
    summarized: bool = False  # 标记该社区是否已经成功生成过摘要
