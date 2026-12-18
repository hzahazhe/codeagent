# ADR-0001：采用 LangGraph、Celery 与 Redis

Status: Accepted  
Date: 2026-10-26

## Context

早期方案计划自行实现 PostgreSQL 任务租约和 AgentGraph 执行引擎。这有学习价值，但会把大量时间花在通用基础设施上，也不利于求职项目展示主流框架经验。

项目仍需要：后台任务、失败重投、Graph checkpoint、人工审批暂停、多 Agent、流式事件、完整审计和可恢复执行。

## Decision

采用以下技术边界：

| 层级 | 技术 | 唯一职责 |
|---|---|---|
| HTTP | FastAPI | REST、SSE、鉴权、命令入口 |
| 后台任务 | Celery | 调度整个 Graph Run、索引、评测和维护任务 |
| Broker/加速 | Redis | Celery broker、短缓存、限流、SSE 唤醒 |
| Agent 工作流 | LangGraph | 节点、条件、循环、子图、interrupt 和 checkpoint |
| 持久化 | PostgreSQL | 业务事实、事件、LangGraph checkpoint、outbox |
| 检索 | PostgreSQL FTS + pgvector | 关键词、向量和混合检索 |

`AgentGraph` 保留为领域术语，代码实现使用 LangGraph。Celery 不通过 Canvas 编排 Graph 节点；LangGraph 不负责仓库索引等通用任务队列。

API 创建 Run 时把 Run、首个 Event 和 Outbox Message 写入同一个数据库事务。Outbox Relay 再把任务发布到 Celery，避免数据库提交与消息发布之间的不一致。

Celery 任务可能重复投递，因此入口必须幂等；LangGraph 恢复必须复用稳定的 `thread_id`。Redis Pub/Sub 只做低延迟通知，断线补读使用 PostgreSQL `run_events`。

## Alternatives considered

### 自研 PostgreSQL lease queue

优点是依赖少、能深入学习调度原理；缺点是需要自行实现抢占、续租、监控、路由、重试和 Worker 运维。拒绝作为当前求职项目主方案。

### 只用 Celery Canvas

适合普通后台任务，但 Agent 工作流需要 checkpoint、共享状态、条件边和 human-in-the-loop。拒绝用它编排 Agent 节点。

### Temporal

耐久工作流能力强，但与 LangGraph 职责重叠，并显著增加部署和学习成本。当前不采用。

### Kafka

适合大规模事件流和多消费者重放；当前事件量、团队规模和部署目标不需要。当前不采用。

## Consequences

正面影响：

- 技术栈更贴近 Python AI 应用招聘；
- 减少自研基础设施，能把时间投入安全、检索、评测和产品闭环；
- Celery/Flower 和 LangGraph 都有成熟调试方式；
- PostgreSQL checkpoint 和事件使恢复、审计更可靠。

负面影响：

- 本地开发增加 Redis、Celery Worker 和 Beat 进程；
- 必须清晰管理 Celery retry 与 LangGraph node retry；
- Redis broker 的 visibility timeout 和持久化需要正确配置；
- LangGraph 升级必须进行 checkpoint 与 interrupt 回归测试。

## Migration / rollback

旧设计尚未进入代码实现，无数据迁移。开发直接以新方案开始。

如果未来更换 broker，Celery task API 和 application command 保持不变；如果更换 Graph 引擎，领域状态、Run Event、Artifact 和 Tool 契约保持稳定，通过 adapter 迁移。

