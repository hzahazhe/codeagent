"""
SQLAlchemy ORM 基础模型 ───────────────────────────────────────────
所有数据库表模型的基类和公共 Mixin。

Repoforge 使用 UUIDv7 作为主键（便于时间排序），
所有时间统一使用 UTC timestamptz。

学习要点（校招数据库与后端架构高频考点）:
- DeclarativeBase: SQLAlchemy 2.0 的声明式映射基类，统一维护全局 MetaData
- Mixin 组合复用: 通过 TimestampMixin / OwnerMixin 横向复用审计与多租户字段，避免重复样板代码
- UUIDv7 vs UUIDv4 vs 自增 ID:
  * 自增 ID：单机写入快，但在分布式/离线生成场景易暴露业务量且难合库
  * UUIDv4：全局唯一且离线可生成，但完全随机导致 B+Tree 索引频繁页分裂（Page Split）和随机 IO
  * UUIDv7（RFC 9562）：前 48 位为单调递增毫秒时间戳 + 后 74 位随机数，兼顾分布式全局唯一与 B+Tree 尾部顺序追加性能
"""

# 延迟求值类型注解
from __future__ import annotations

# 标准库 enum：用于给 pg_enum 工厂函数提供通用枚举类型约束
import enum
# 标准库 random：用于生成 UUIDv7 的随机位段（rand_a 与 rand_b）
import random
# 标准库 uuid：提供 UUID 值对象构造与类型定义
import uuid
# UTC 与 datetime：用于获取标准 UTC 毫秒时间戳及默认列值
from datetime import UTC, datetime

# DateTime 映射带时区时间戳列；Enum 构造 PG 原生枚举列；func 用于生成数据库服务端函数表达式
from sqlalchemy import DateTime, Enum, func
# PostgreSQL 原生 UUID 列类型（固定 16 字节存储）
from sqlalchemy.dialects.postgresql import UUID
# SQLAlchemy 2.0 声明式基类及强类型列定义工具
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_uuid7() -> uuid.UUID:
    """
    生成 UUIDv7（时间排序版 UUID，遵循 RFC 9562 位布局规范）。

    UUIDv7 的位布局（共 128 位，从高位 bit 127 到低位 bit 0）:
        | 48 bits 毫秒时间戳 | 4 bits 版本(=7) | 12 bits rand_a |
        | 2 bits 变体(=0b10) | 62 bits rand_b |

    为什么不用 UUIDv4？
    v4 完全随机，插入时 B-Tree 索引页会到处跳，写放大和页分裂严重；
    v7 的前 48 位是时间戳，新数据总是追加到索引尾部，
    写入局部性（Buffer Pool 缓存命中率）好，按时间范围排序也能直接利用主键顺序。

    工程踩坑记录（非常好的面试排障案例）：
    这里必须用 `uuid.UUID(int=...)` 通过整数位运算拼装 128 位值。
    之前用 `bytes([...])` 手工拼单字节数组时，`(rand << 4)` 超过单字节上限 255
    会直接抛 ValueError——那会导致所有依赖该默认值的 INSERT 全部失败。
    """
    # 获取当前 UTC 的 Unix 毫秒级时间戳（整数），48 位可表示约 8900 年（直到公元 10889 年）
    timestamp_ms = int(datetime.now(UTC).timestamp() * 1000)
    # 生成 12 位随机数 rand_a（同一毫秒内的碰撞防护位段之一）
    rand_a = random.getrandbits(12)
    # 生成 62 位随机数 rand_b（提供充裕的熵，极低碰撞概率）
    rand_b = random.getrandbits(62)

    # 1. 取时间戳低 48 位（& 0xFFFFFFFFFFFF 防溢出），左移 80 位放置到 128 位整数的最高位 [127..80]
    value = (timestamp_ms & 0xFFFFFFFFFFFF) << 80  # 48 位时间戳，占最高位
    # 2. 按位或写入 4 位版本号 0x7（二进制 0111），左移 76 位放置到 [79..76]
    value |= 0x7 << 76  # 版本号 = 7
    # 3. 按位或写入 12 位 rand_a，左移 64 位放置到 [75..64]
    value |= rand_a << 64  # rand_a（12 位）
    # 4. 按位或写入 2 位 RFC 4122/9562 标准变体标志 0b10，左移 62 位放置到 [63..62]
    value |= 0b10 << 62  # RFC 4122 变体
    # 5. 按位或写入低 62 位随机数 rand_b，放置到 [61..0]
    value |= rand_b  # rand_b（62 位）

    # 直接由完整 128 位无符号整数构造标准 uuid.UUID 实例
    return uuid.UUID(int=value)


# 单用户模式下的默认所有者固定常量。
# 为什么固定 UUID 而不是每次随机生成？
# 这样本地开发多次重建数据库、跨进程重启或跑测试时，"我的仓库/任务" 始终归属于同一个稳定主体，便于查询与调试。
LOCAL_OWNER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def default_owner_id() -> uuid.UUID:
    """返回默认所有者 ID（设计为函数而不是直接写常量，便于将来接入认证体系后无缝替换为读取当前上下文登录用户）。"""
    return LOCAL_OWNER_ID


class TimestampMixin:
    """
    公共时间戳 Mixin：为继承该 Mixin 的表统一添加 created_at 和 updated_at 审计列。

    所有时间统一使用 UTC timestamptz 存储，展示时再由前端转换为用户本地时区，
    避免跨时区部署或夏令时切换引发时间错乱。
    """

    # 创建时间列：
    # - DateTime(timezone=True)：在 PostgreSQL 映射为 TIMESTAMPTZ
    # - default=lambda: ...：ORM 插入时在 Python 侧生成默认 UTC 时间（传函数而非调用结果，确保每次插入取最新时间）
    # - server_default=func.now()：数据库 DDL 层的 DEFAULT now() 兜底，即使通过手工 SQL 插入也有值
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    # 更新时间列：在 created_at 基础上额外配置 onupdate，每次通过 ORM 修改该行记录时自动刷新为最新 UTC 时间
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class OwnerMixin:
    """
    多租户/归属权 Mixin：为业务资源表统一添加所有者 ID（owner_id）。

    架构前瞻性（Evolutionary Architecture）：
    即使项目早期运行在本地单用户模式下，也在核心表上预留 owner_id 字段并建立索引，
    将来演进为多用户 SaaS 时无需做破坏性的全表大迁移。

    关键踩坑提醒：必须提供 default！
    owner_id 在数据库里是 NOT NULL，而当前单用户阶段的业务代码（API、Worker）
    创建实体时都不显式传 owner_id——如果不给 default，任何 INSERT 都会直接
    抛 PostgreSQL NotNullViolation。单用户模式下统一落到 LOCAL_OWNER_ID，
    将来接入认证后把 default_owner_id 替换为"当前登录用户"即可平滑演进。
    """

    # 所有者 UUID 列：非空、建 B-Tree 索引（加速按用户隔离查询）、默认调用 default_owner_id 函数
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        index=True,
        default=default_owner_id,
    )


def pg_enum(
    enum_cls: type[enum.Enum],
    name: str,
    *,
    create_type: bool = True,
) -> Enum:
    """
    构造与 Alembic 迁移严格对齐的 PostgreSQL 原生 Enum 列类型。

    工程踩坑说明（校招高频 SQLAlchemy + PostgreSQL 实战坑）：
    直接写 `sa.Enum(MyStrEnum)` 时，SQLAlchemy 默认：
    1. 使用枚举成员**名称**（如 `'REGISTERED'`、`'QUEUED'` 大写）而非 `.value`（`'registered'` 小写）；
    2. 生成无下划线的类型名（如 `repositorystatus`）而非迁移脚本中的蛇形类型名（`repository_status`）。
    一旦连上真实 PostgreSQL，写入或按状态过滤会立即报 `InvalidTextRepresentation` 或类型不存在。
    通过本工厂统一传入 `name` 与 `values_callable`，确保 ORM 与迁移 DDL 100% 一致。
    """
    return Enum(
        enum_cls,
        name=name,  # 显式绑定 PostgreSQL 中的蛇形 ENUM 类型名（与 0001_initial.py 严格一致）
        values_callable=lambda obj: [str(member.value) for member in obj],  # 强制使用小写 .value 而非大写 .name
        create_type=create_type,  # 多列复用同一 PG 枚举类型时（如 memory_type），从列传 False 避免重复建类型
    )


class Base(DeclarativeBase):
    """
    RepoForge 所有 ORM 模型的公共声明式基类。
    所有继承自 Base 的表模型都会自动注册到 Base.metadata 中，供 SQLAlchemy 建表与 Alembic 迁移对比使用。
    """

    # 继承 DeclarativeBase 即可获得完整的 SQLAlchemy 2.0 ORM 映射能力，此处无需额外覆盖方法
    pass
