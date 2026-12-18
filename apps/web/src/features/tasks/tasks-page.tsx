/**
 * 任务管理页面 ──────────────────────────────────────────────
 *
 * 用户可以:
 * - 创建新任务（代码问答 / Bug 修复 / 小功能开发）
 * - 查看已有任务列表
 * - 为任务启动新的 Run
 * - 查看每个 Run 的状态
 *
 * 创建任务 → 启动 Run → Agent 开始工作
 */

import { useState } from "react"
import { useNavigate } from "react-router-dom"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { apiGet, apiPost } from "@/shared/api/client"

/* ── 类型 ──────────────────────────────────────────── */

interface TaskItem {
  id: string
  repository_id: string
  task_type: string
  title: string
  status: string
  request: string
}

interface RepositoryItem {
  id: string
  name: string
  status: string
}

interface RunItem {
  id: string
  task_id: string
  status: string
  graph_key: string
  created_at: string
}

/* ── 任务类型显示 ──────────────────────────────────── */

const taskTypeLabels: Record<string, { label: string; icon: string }> = {
  code_question: { label: "代码问答", icon: "💬" },
  bug_fix: { label: "Bug 修复", icon: "🐛" },
  small_feature: { label: "功能开发", icon: "✨" },
}

const statusColors: Record<string, string> = {
  open: "bg-blue-100 text-blue-700",
  in_progress: "bg-amber-100 text-amber-700",
  completed: "bg-green-100 text-green-700",
  cancelled: "bg-gray-100 text-gray-500",
}

/* ── 主组件 ────────────────────────────────────────── */

export function TasksPage() {
  const queryClient = useQueryClient()
  const [showCreate, setShowCreate] = useState(false)

  // 获取任务列表
  const { data: tasksData, isLoading } = useQuery({
    queryKey: ["tasks"],
    queryFn: () => apiGet<{ items: TaskItem[]; total: number }>("/tasks"),
  })

  // 获取仓库列表（创建任务时需要选择仓库）
  const { data: reposData } = useQuery({
    queryKey: ["repositories"],
    queryFn: () => apiGet<{ items: RepositoryItem[]; total: number }>("/repositories"),
  })

  const tasks = tasksData?.items ?? []

  return (
    <div className="p-8">
      {/* 页头 */}
      <div className="mb-8 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">任务</h1>
          <p className="mt-1 text-sm text-gray-500">
            提交代码问题、Bug 或功能需求，让 Agent 帮你处理
          </p>
        </div>
        <button
          onClick={() => setShowCreate(true)}
          className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 transition-colors"
        >
          新建任务
        </button>
      </div>

      {/* 创建表单 */}
      {showCreate && (
        <TaskCreateForm
          repositories={reposData?.items ?? []}
          onClose={() => setShowCreate(false)}
          onCreated={() => {
            queryClient.invalidateQueries({ queryKey: ["tasks"] })
            setShowCreate(false)
          }}
        />
      )}

      {/* 任务列表 */}
      {isLoading ? (
        <div className="space-y-3">
          {[1, 2].map((i) => (
            <div key={i} className="h-24 animate-pulse rounded-lg bg-gray-100" />
          ))}
        </div>
      ) : tasks.length === 0 ? (
        <div className="flex flex-col items-center justify-center rounded-lg border-2 border-dashed border-gray-300 p-16 text-center">
          <div className="mb-4 text-5xl">📋</div>
          <h3 className="text-lg font-medium text-gray-900">还没有任务</h3>
          <p className="mt-1 text-sm text-gray-500">
            提交 Bug 修复、代码问答或功能开发需求
          </p>
          <button
            onClick={() => setShowCreate(true)}
            className="mt-6 rounded-lg bg-blue-600 px-6 py-2.5 text-sm font-medium text-white hover:bg-blue-700 transition-colors"
          >
            创建第一个任务
          </button>
        </div>
      ) : (
        <div className="space-y-3">
          {tasks.map((task) => (
            <TaskCard key={task.id} task={task} />
          ))}
        </div>
      )}
    </div>
  )
}

/* ── 任务卡片 ──────────────────────────────────────── */

function TaskCard({ task }: { task: TaskItem }) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const tcfg = taskTypeLabels[task.task_type] ?? { label: task.task_type, icon: "📌" }

  // 创建 Run mutation
  const runMutation = useMutation({
    mutationFn: () =>
      apiPost<RunItem>(`/tasks/${task.id}/runs`, {
        mode: task.task_type,
        graph_key: task.task_type === "code_question" ? "code_question_v1" : "software_change_v1",
        budgets: { max_model_tokens: 120000, max_tool_calls: 80, max_wall_time_seconds: 1800 },
      }),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ["tasks"] })
      navigate(`/runs/${data.id}`)
    },
  })

  return (
    <div className="rounded-lg border border-gray-200 bg-white p-5 shadow-sm transition-shadow hover:shadow-md">
      <div className="flex items-start justify-between">
        <div className="flex items-center gap-3">
          <span className="text-xl">{tcfg.icon}</span>
          <div>
            <h3 className="font-semibold text-gray-900">{task.title}</h3>
            <p className="mt-0.5 text-xs text-gray-500">{tcfg.label}</p>
          </div>
        </div>
        <span className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${statusColors[task.status] ?? ""}`}>
          {task.status === "open" ? "待处理" : task.status === "in_progress" ? "执行中" : task.status === "completed" ? "已完成" : task.status}
        </span>
      </div>
      <p className="mt-3 line-clamp-2 text-sm text-gray-600">{task.request}</p>
      <div className="mt-3 flex gap-2">
        {task.status === "open" && (
          <button
            onClick={() => runMutation.mutate()}
            disabled={runMutation.isPending}
            className="rounded bg-green-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-green-700 disabled:opacity-50 transition-colors"
          >
            {runMutation.isPending ? "启动中..." : "启动 Run"}
          </button>
        )}
      </div>
    </div>
  )
}

/* ── 创建表单 ──────────────────────────────────────── */

function TaskCreateForm({
  repositories,
  onClose,
  onCreated,
}: {
  repositories: RepositoryItem[]
  onClose: () => void
  onCreated: () => void
}) {
  const [repoId, setRepoId] = useState(repositories[0]?.id ?? "")
  const [taskType, setTaskType] = useState("bug_fix")
  const [title, setTitle] = useState("")
  const [request, setRequest] = useState("")
  const [error, setError] = useState("")

  const createMutation = useMutation({
    mutationFn: (body: object) => apiPost<TaskItem>("/tasks", body),
    onSuccess: () => onCreated(),
    onError: (err: Error) => setError(err.message),
  })

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    if (!repoId || !title.trim() || !request.trim()) return
    createMutation.mutate({
      repository_id: repoId,
      task_type: taskType,
      title,
      request,
    })
  }

  return (
    <div className="mb-6 rounded-lg border border-blue-200 bg-blue-50 p-6">
      <h2 className="mb-4 text-lg font-semibold text-gray-900">新建任务</h2>
      <form onSubmit={handleSubmit} className="space-y-4">
        {/* 仓库选择 */}
        <div>
          <label className="block text-sm font-medium text-gray-700">目标仓库</label>
          <select
            value={repoId}
            onChange={(e) => setRepoId(e.target.value)}
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            {repositories.length === 0 && <option value="">请先导入仓库</option>}
            {repositories.map((r) => (
              <option key={r.id} value={r.id}>{r.name}</option>
            ))}
          </select>
        </div>

        {/* 任务类型 */}
        <div>
          <label className="block text-sm font-medium text-gray-700">任务类型</label>
          <div className="mt-2 flex gap-3">
            {Object.entries(taskTypeLabels).map(([value, cfg]) => (
              <button
                key={value}
                type="button"
                onClick={() => setTaskType(value)}
                className={`flex items-center gap-1.5 rounded-lg border px-3 py-2 text-sm transition-colors ${
                  taskType === value
                    ? "border-blue-500 bg-blue-100 text-blue-700"
                    : "border-gray-300 bg-white text-gray-600 hover:bg-gray-50"
                }`}
              >
                {cfg.icon} {cfg.label}
              </button>
            ))}
          </div>
        </div>

        {/* 标题 */}
        <div>
          <label className="block text-sm font-medium text-gray-700">标题</label>
          <input
            type="text"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={taskType === "bug_fix" ? "例如: 修复订单金额为负数时仍能创建订单" : "描述你的需求..."}
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
            required
          />
        </div>

        {/* 详细描述 */}
        <div>
          <label className="block text-sm font-medium text-gray-700">详细描述</label>
          <textarea
            value={request}
            onChange={(e) => setRequest(e.target.value)}
            placeholder="尽可能详细地描述问题或需求，包括预期行为、复现步骤等..."
            rows={5}
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
            required
          />
        </div>

        {error && (
          <div className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</div>
        )}

        <div className="flex gap-3">
          <button
            type="submit"
            disabled={createMutation.isPending}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
          >
            {createMutation.isPending ? "创建中..." : "创建任务"}
          </button>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg bg-white px-4 py-2 text-sm font-medium text-gray-700 ring-1 ring-gray-300 hover:bg-gray-50 transition-colors"
          >
            取消
          </button>
        </div>
      </form>
    </div>
  )
}