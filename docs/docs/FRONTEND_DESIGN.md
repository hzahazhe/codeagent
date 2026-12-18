# RepoForge 前端详细设计

> 文档状态：Implementation Baseline v1.0  
> 更新日期：2026-10-26  
> 技术基线：[TECH_STACK.md](./TECH_STACK.md)  
> 后端契约：[BACKEND_DESIGN.md](./BACKEND_DESIGN.md)

---

## 1. 产品体验目标

前端不是聊天框套壳，而是 Agent 工程控制台。用户在一个界面中完成：

1. 导入并索引仓库；
2. 提交代码问题、Bug 或小功能任务；
3. 观察 AgentGraph、节点、工具、预算和流式进度；
4. 审查计划和 Diff，并决定是否批准；
5. 查看测试、验证和最终证据；
6. 检查记忆如何被读取和写入；
7. 运行评测并比较版本。

设计原则：证据优先、状态明确、危险操作显式、失败可恢复、细节渐进披露。

## 2. 信息架构与路由

```text
/
├─ /repositories
│  ├─ /new
│  └─ /:repositoryId
│      ├─ overview
│      ├─ files
│      ├─ symbols
│      ├─ search
│      └─ tasks
├─ /tasks/:taskId
├─ /runs/:runId
│  ├─ timeline
│  ├─ graph
│  ├─ artifacts
│  ├─ diff
│  ├─ tools
│  ├─ memory
│  └─ diagnostics
├─ /approvals
├─ /evaluations
│  ├─ suites
│  └─ runs/:evaluationRunId
└─ /settings
   ├─ models
   ├─ tools
   └─ privacy
```

tab、过滤条件、选中 node 和 artifact 使用 URL search params，以便刷新和分享；弹窗开关等瞬时状态留在组件中。

## 3. 页面布局

桌面端使用三栏结构：

```text
┌──────────────┬──────────────────────────────────┬────────────────────┐
│ Global Nav   │ Main Workspace                   │ Inspector          │
│ repositories │ timeline / graph / diff / search │ node/tool/evidence │
│ runs         │                                  │ approval           │
│ evaluations  │                                  │                    │
└──────────────┴──────────────────────────────────┴────────────────────┘
```

- 左栏 224px，可折叠；
- 主区自适应，最小 640px；
- Inspector 360–480px，可关闭；
- 小屏下 Inspector 变成 drawer，图和 Diff 不强行三栏；
- 顶部固定显示 Run 状态、连接状态、预算、取消/恢复动作。

## 4. 前端目录

```text
apps/web/src/
├─ app/
│  ├─ router.tsx
│  ├─ providers.tsx
│  ├─ query-client.ts
│  └─ error-boundary.tsx
├─ routes/                    # 路由级组件，只做编排
├─ features/
│  ├─ repositories/
│  ├─ tasks/
│  ├─ runs/
│  ├─ graph/
│  ├─ approvals/
│  ├─ artifacts/
│  ├─ memory/
│  └─ evaluations/
├─ entities/                  # 领域展示组件与 query hooks
├─ shared/
│  ├─ api/
│  │  ├─ generated/           # OpenAPI 生成，禁止手改
│  │  ├─ client.ts
│  │  ├─ errors.ts
│  │  └─ sse.ts
│  ├─ ui/
│  ├─ hooks/
│  ├─ lib/
│  ├─ styles/
│  └─ test/
├─ main.tsx
└─ vite-env.d.ts
```

规则：

- `shared` 不导入 feature；
- feature 之间不深层导入内部文件，只通过公开 `index.ts`；
- route 不直接 fetch；
- UI 组件不直接理解后端 event payload；
- generated 目录由 CI 验证无漂移。

## 5. API 客户端

后端 OpenAPI 生成 TypeScript 类型，使用一个轻量 typed fetch client。所有请求经过：

```text
build URL
 → request id / idempotency key
 → credentials
 → timeout / abort signal
 → parse content type
 → validate selected boundary payload
 → normalize ApiError
```

标准错误：

```ts
export type ApiError = {
  code: string;
  message: string;
  details?: unknown;
  requestId?: string;
  status: number;
};
```

GET 通过 TanStack Query；POST/decision/cancel 使用 mutation。mutation 成功后按资源关系精准更新或失效 cache，避免全站刷新。

Query key factory：

```ts
export const runKeys = {
  all: ['runs'] as const,
  detail: (id: string) => [...runKeys.all, 'detail', id] as const,
  graph: (id: string) => [...runKeys.detail(id), 'graph'] as const,
  artifacts: (id: string) => [...runKeys.detail(id), 'artifacts'] as const,
};
```

## 6. 状态管理

### 6.1 所有权

| 数据 | 存放位置 | 原因 |
|---|---|---|
| Repository、Task、Run 快照 | TanStack Query | 服务端事实，有缓存生命周期 |
| Approval、Artifact 列表 | TanStack Query | 可独立获取和失效 |
| SSE connection/cursor/delta buffer | Zustand `runStreamStore` | 高频瞬时更新 |
| 当前 tab/node/filter | URL | 可刷新、可分享 |
| 未提交表单 | React Hook Form | 生命周期局部 |
| Graph viewport | 组件/按 run session store | 不属于业务事实 |

### 6.2 禁止事项

- 禁止把完整 Run 同时存入 Zustand 和 Query；
- 禁止在 render 中直接根据一串事件重算全历史；
- 禁止以 optimistic UI 假装审批已经执行；
- 禁止把后端状态机复制成另一套前端状态机。

后端快照是权威状态，事件用于低延迟投影。发生序列缺口时停止投影，触发补读或快照刷新。

## 7. SSE 客户端

### 7.1 生命周期

```text
load run snapshot
 → connect SSE from snapshot.last_event_seq
 → validate event with Zod discriminated union
 → ignore duplicate seq
 → detect gap
 → reduce stream state / update Query cache
 → reconnect with last committed seq
```

原生 `EventSource` 无法设置任意 Header。MVP 同源 cookie 模式直接使用；若未来必须 Bearer Header，则改用 fetch streaming polyfill，而不是把 token 放 URL。

### 7.2 Store 形状

```ts
type RunStreamState = {
  runId: string | null;
  connection: 'idle' | 'connecting' | 'open' | 'retrying' | 'closed';
  lastSeq: number;
  provisionalTextByNode: Record<string, string>;
  recentEvents: RunEvent[];
  retryCount: number;
  connect(runId: string, after: number): void;
  disconnect(): void;
};
```

最多保留最近 500 条事件用于界面；完整历史分页读取。delta 按 animation frame 或 50ms 批量提交，避免每 token render。

### 7.3 重连

- 1s、2s、4s、8s、最高 15s，加 jitter；
- 页面隐藏时降低频率，但不中断正在等待审批的提示；
- 浏览器恢复在线立即重连；
- 收到终态事件后保持 2 秒以接收尾部 usage/artifact，再关闭；
- `cursor_expired` 时清空临时 delta，重新拉取快照。

## 8. Run 工作台

### 8.1 顶部状态条

显示：

- 状态与持续时间；
- SSE 在线/重连；
- 当前阶段和节点；
- Token、费用、工具次数、墙钟预算；
- Pending approval 数；
- Cancel/Resume 操作。

状态颜色不是唯一表达，必须同时有文字和图标。

### 8.2 Timeline

事件按阶段分组：分析、计划、审批、编码、测试、审查、验证。默认展示人类可读摘要；展开后显示输入来源、工具参数摘要、耗时、usage、artifact 和 request id。

不展示模型隐藏推理。展示的是系统生成的行动说明、观察、证据和可审计决策。

### 8.3 Graph

React Flow 数据映射：

```ts
type GraphNodeData = {
  key: string;
  label: string;
  agentRole?: string;
  status: NodeStatus;
  attempt: number;
  durationMs?: number;
  tokenUsage?: number;
  hasApproval: boolean;
  errorSummary?: string;
};
```

视觉约定：

- 灰：pending；蓝色脉冲：running；
- 琥珀：waiting approval；绿：succeeded；
- 红：failed；浅灰虚线：skipped；
- 循环边显示 attempt 数，不用无限动画；
- 点击节点只修改 URL 的 `node` 参数并打开 Inspector。

Graph 默认来自后端布局提示；前端可做局部自动布局，但不得改变业务边。

### 8.4 Node Inspector

包含：

- 目标、Agent profile、模型和 Prompt version；
- 输入 artifact/检索来源；
- 用户可见输出与结构化结果；
- 工具调用；
- verifier checks；
- 时间、Token、费用；
- retry 和错误链。

大 payload 按需加载，避免首次载入 Run 时下载所有日志。

## 9. 仓库页面

### 9.1 导入页

字段：本地路径、显示名、默认索引语言、排除规则。路径输入只提交字符串，后端做真实路径和权限校验。

结果明确展示：

- 是否为 Git 仓库；
- 当前 commit 和 dirty 状态；
- 文件/符号/chunk 数；
- parser 和 embedding 版本；
- 索引错误及重试入口。

### 9.2 文件和符号浏览

- 左侧虚拟化文件树；
- Monaco 只读模式；
- 符号 outline 和引用跳转；
- URL 保存 path、line、symbol；
- 二进制或超大文件显示元数据，不强制渲染。

### 9.3 代码搜索

显示每个命中的路径、行号、符号、召回来源、分数和 revision。调试模式可展示 lexical/vector/structural 的分项排名，普通用户默认隐藏。

## 10. 任务创建

任务类型：

- `code_question`
- `bug_fix`
- `small_feature`

共同字段：Repository、目标描述、约束、base revision。Bug 可附错误日志和复现命令；Feature 可填写验收标准。

提交前显示预计权限：只读任务无需写审批；代码变更任务将在计划后请求审批。不要让用户在任务刚创建时批准尚未生成的未知 Diff。

## 11. 审批与 Diff

### 11.1 审批卡片

必须显示：

- 准备执行的动作；
- 影响文件/命令/网络域名；
- 为什么需要；
- 风险等级；
- 计划、Diff 或命令 artifact；
- 审批范围和过期时间；
- Approve/Reject，拒绝理由可选。

按钮点击后禁用并显示 mutation 状态；`409` 表示已被决定，刷新真实状态。批准不做乐观成功展示。

### 11.2 Diff Viewer

- 文件列表显示 added/modified/deleted、行数和风险标记；
- Monaco side-by-side / inline 切换；
- 默认折叠生成文件和超大文件；
- 支持跳转到测试错误行；
- secret 命中、二进制、大文件、依赖 lockfile 显示显著警告；
- MVP 的评论可作为审批备注，不做多人实时协作。

## 12. Artifact 与证据

Artifact 类型图标化：plan、patch、test_report、review_report、verifier_report、log、retrieval_trace。

最终结果页按验收标准展示：

```text
验收项 → verdict → supporting artifacts → source events
```

下载或查看 artifact 都通过受权 API，不直接暴露任意文件系统路径。文本输出默认转义；Markdown 只支持白名单语法并经过 sanitization。

## 13. 记忆页面

页面分为：

- 本次使用的记忆：内容、来源、相关性、是否影响决策；
- 待晋升候选：证据、scope、置信度、冲突；
- 已保存记忆：类型、revision、最后验证、失效条件；
- 演化实验：候选版本、基线、评测差异、审批状态。

用户可拒绝/删除候选和正式记忆。删除需要二次确认并留下删除审计，但不再向 Agent 检索暴露。

## 14. 评测页面

核心视图：

- Suite 列表和 case 数；
- 版本 A/B 选择；
- pass rate、任务耗时、Token、费用、安全违规；
- 每个 case 的 verdict 差异；
- regression 列表；
- 发布门禁结论。

图表必须附表格或可访问摘要。费用和 pass rate 不使用双 Y 轴制造误导。

## 15. 表单与校验

- React Hook Form 管理表单；
- Zod schema 提供前端即时校验；
- 服务端仍是最终权威；
- 字段错误映射到控件，非字段错误显示 error summary；
- 提交失败保留用户输入；
- 所有 destructive action 显示具体对象名，不使用泛化“确定吗”。

## 16. 加载、空态和错误

| 场景 | 处理 |
|---|---|
| 首次页面加载 | 与最终布局一致的 skeleton |
| 后台 refetch | 保留旧内容，小型刷新提示 |
| SSE 重连 | 顶部非阻断提示，保留已提交数据 |
| Run 失败 | 显示失败节点、可恢复性和 request id |
| 权限拒绝 | 解释缺少的 capability，不隐藏按钮后让用户困惑 |
| 无仓库 | 引导导入示例仓库 |
| 无评测 | 引导创建最小 5-case suite |
| 未知事件版本 | 停止应用该事件，刷新快照并报告兼容错误 |

全局 Error Boundary 仅处理未预期 render 错误；业务错误在 feature 层处理。

## 17. 可访问性

- 键盘可完成导航、审批、tab 和 Diff 文件切换；
- focus ring 不移除；
- Graph 提供等价的节点列表视图；
- 运行事件新增使用 `aria-live="polite"` 的节流摘要，不逐 token 朗读；
- 颜色对比达到 WCAG AA；
- 图标按钮有可读名称；
- 弹窗锁定 focus 并支持 Escape；
- `prefers-reduced-motion` 下禁用脉冲和大范围动画。

## 18. 性能

- 路由级 code splitting；
- Monaco、React Flow、Recharts 按页懒加载；
- Timeline 和文件树虚拟化；
- delta 批量 render；
- Run 快照只包含摘要，大 artifact 按需加载；
- Query stale time 按数据稳定度设置；
- 搜索输入 250ms debounce，并取消旧请求；
- 生产构建输出 bundle 分析，主入口目标 gzip < 250KB，不含懒加载编辑器。

## 19. 安全

- 模型、仓库、工具输出默认按纯文本渲染；
- Markdown 使用严格 allowlist，禁止原始 HTML；
- 外链加 `rel="noopener noreferrer"`，显示目标域名；
- 不使用 `dangerouslySetInnerHTML`，除封装的 sanitizer 组件；
- 不把 API key 放 localStorage、bundle 或 URL；
- 若引入 cookie session，使用 HttpOnly、Secure、SameSite，并对 mutation 加 CSRF 防护；
- 前端隐藏能力不是授权，所有权限后端重新校验；
- 日志/错误反馈不显示 secret 和完整 prompt。

## 20. 前端测试

### 20.1 单元测试

- event schema 和 reducer；
- query key；
- budget/usage formatter；
- error normalization；
- Graph status mapping；
- URL state codec。

### 20.2 组件测试

Testing Library + MSW：

- 创建任务校验和错误保持；
- 审批冲突；
- Run 状态条；
- Diff 风险警告；
- Graph Inspector；
- cursor expired 恢复。

测试用户可见行为，不断言组件内部 state。

### 20.3 E2E

Playwright 最少覆盖：

1. 导入示例仓库并完成索引；
2. 提问并看到带来源回答；
3. 创建 Bug 修复任务；
4. 实时看到 Graph 节点变化；
5. 审批计划；
6. 查看 Diff、测试和 verifier；
7. 页面刷新后从 cursor 恢复；
8. 拒绝危险动作；
9. Worker 重启后 Run 继续；
10. 比较一次评测结果。

E2E 使用固定 fake model 和 deterministic fixtures；真实模型回归属于独立 eval job，不能让普通 CI 变得随机和昂贵。

## 21. 组件交付顺序

1. App shell、router、design tokens、API client；
2. Repository 列表/导入/索引状态；
3. Task 创建和详情；
4. Run 快照、SSE、Timeline；
5. Graph 与 Inspector；
6. Approval 和 Monaco Diff；
7. Tool/Artifact/Test/Verifier 证据；
8. 代码浏览和混合搜索；
9. Memory 页面；
10. Evaluation dashboard；
11. 可访问性、性能和 E2E 收口。

每个阶段连接真实 API 或 MSW 契约，禁止长期维护一套与 OpenAPI 脱节的手写假数据类型。

## 22. 前端完成标准

- 三条核心任务路径不依赖手工刷新；
- SSE 断线、事件重复和游标过期均可恢复；
- Graph、Timeline、Diff 和最终证据状态一致；
- 用户能在批准前看清动作、范围和风险；
- 刷新页面不会丢失已提交结果和 URL 上的工作上下文；
- 关键页面具备键盘和屏幕阅读器替代路径；
- 所有边界数据经过类型或运行时校验；
- 单元、组件、构建和核心 E2E 在 CI 中通过。

