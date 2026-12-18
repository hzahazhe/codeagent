/**
 * 仓库管理页面 ──────────────────────────────────────────────
 *
 * 用户可以:
 * - 查看已导入的仓库列表
 * - 导入新的本地 Git 仓库
 * - 查看每个仓库的索引状态
 *
 * 采用 Tailwind CSS 构建响应式布局。
 */

import { useState, type FormEvent } from "react"
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { apiGet, apiPost } from "@/shared/api/client"

/* ── 类型定义 ─────────────────────────────────────── */

interface RepositoryItem {
  id: string
  name: string
  source_path: string
  status: string
  language: string | null
  default_branch: string
}

interface RepositoryList {
  items: RepositoryItem[]
  total: number
}

/* ── 状态标签颜色映射 ──────────────────────────────── */

interface StatusStyle {
  label: string
  color: string
}

/**
 * 兜底样式单独抽成常量，而不是写 `statusConfig.registered`。
 * 原因：tsconfig 打开了 noUncheckedIndexedAccess，
 * `statusConfig["registered"]` 这类下标访问的结果类型是 `StatusStyle | undefined`，
 * 拿它当兜底值等于"用一个可能 undefined 的值去兜另一个可能 undefined 的值"。
 * 抽成常量后类型是确定的 StatusStyle，后端返回新状态时前端也不会崩。
 */
const FALLBACK_STATUS: StatusStyle = { label: "未知", color: "bg-gray-100 text-gray-700" }

const statusConfig: Record<string, StatusStyle> = {
  registered: { label: "已登记", color: "bg-gray-100 text-gray-700" },
  indexing: { label: "索引中", color: "bg-blue-100 text-blue-700" },
  indexed: { label: "已索引", color: "bg-green-100 text-green-700" },
  index_failed: { label: "索引失败", color: "bg-red-100 text-red-700" },
}

/* ── 组件 ──────────────────────────────────────────── */

export function RepositoriesPage() {
  const [showImport, setShowImport] = useState(false)
  const queryClient = useQueryClient()

  // 获取仓库列表
  const { data, isLoading } = useQuery({
    queryKey: ["repositories"],
    queryFn: () => apiGet<RepositoryList>("/repositories"),
  })

  // 导入仓库 mutation
  const importMutation = useMutation({
    mutationFn: (body: { name: string; source_path: string; language?: string }) =>
      apiPost<RepositoryItem>("/repositories", body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["repositories"] })
      setShowImport(false)
    },
  })

  return (
    <div className="p-8">
      {/* 页头 */}
      <div className="mb-8 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">仓库</h1>
          <p className="mt-1 text-sm text-gray-500">
            导入本地 Git 仓库，让 Agent 理解你的代码
          </p>
        </div>
        <button
          onClick={() => setShowImport(true)}
          className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 focus:ring-2 focus:ring-blue-500 focus:outline-none transition-colors"
        >
          导入仓库
        </button>
      </div>

      {/* 导入表单 */}
      {showImport && (
        <ImportForm
          onSubmit={(data) => importMutation.mutate(data)}
          onCancel={() => setShowImport(false)}
          isPending={importMutation.isPending}
          error={importMutation.error?.message}
        />
      )}

      {/* 仓库列表 */}
      {isLoading ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-20 animate-pulse rounded-lg bg-gray-100" />
          ))}
        </div>
      ) : !data?.items.length ? (
        <EmptyState onImport={() => setShowImport(true)} />
      ) : (
        <div className="space-y-3">
          {data.items.map((repo) => (
            <RepositoryCard key={repo.id} repo={repo} />
          ))}
        </div>
      )}
    </div>
  )
}

/* ── 子组件 ────────────────────────────────────────── */

function ImportForm({
  onSubmit,
  onCancel,
  isPending,
  error,
}: {
  onSubmit: (data: { name: string; source_path: string; language?: string }) => void
  onCancel: () => void
  isPending: boolean
  error?: string
}) {
  const [name, setName] = useState("")
  const [sourcePath, setSourcePath] = useState("")
  const [language, setLanguage] = useState("")

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim() || !sourcePath.trim()) return
    onSubmit({ name, source_path: sourcePath, language: language || undefined })
  }

  return (
    <div className="mb-6 rounded-lg border border-blue-200 bg-blue-50 p-6">
      <h2 className="mb-4 text-lg font-semibold text-gray-900">导入本地仓库</h2>
      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label className="block text-sm font-medium text-gray-700">
            仓库名称 <span className="text-red-500">*</span>
          </label>
          <input
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="例如: my-project"
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:ring-2 focus:ring-blue-200 focus:outline-none"
            required
          />
        </div>
        <div>
          <label className="block text-sm font-medium text-gray-700">
            本地路径 <span className="text-red-500">*</span>
          </label>
          <input
            type="text"
            value={sourcePath}
            onChange={(e) => setSourcePath(e.target.value)}
            placeholder={"例如: D:\\code\\my-project"}
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm font-mono focus:border-blue-500 focus:ring-2 focus:ring-blue-200 focus:outline-none"
            required
          />
          <p className="mt-1 text-xs text-gray-500">
            必须是 Git 仓库的根目录，系统只会读取不会修改
          </p>
        </div>
        <div>
          <label className="block text-sm font-medium text-gray-700">主要语言（可选）</label>
          <select
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
            className="mt-1 w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none"
          >
            <option value="">自动检测</option>
            <option value="python">Python</option>
            <option value="typescript">TypeScript</option>
            <option value="javascript">JavaScript</option>
            <option value="go">Go</option>
            <option value="rust">Rust</option>
            <option value="java">Java</option>
          </select>
        </div>

        {error && (
          <div className="rounded-lg bg-red-50 p-3 text-sm text-red-700">
            导入失败: {error}
          </div>
        )}

        <div className="flex gap-3">
          <button
            type="submit"
            disabled={isPending}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 transition-colors"
          >
            {isPending ? "导入中..." : "确认导入"}
          </button>
          <button
            type="button"
            onClick={onCancel}
            className="rounded-lg bg-white px-4 py-2 text-sm font-medium text-gray-700 ring-1 ring-gray-300 hover:bg-gray-50 transition-colors"
          >
            取消
          </button>
        </div>
      </form>
    </div>
  )
}

function RepositoryCard({ repo }: { repo: RepositoryItem }) {
  const cfg = statusConfig[repo.status] ?? FALLBACK_STATUS

  return (
    <div className="rounded-lg border border-gray-200 bg-white p-5 shadow-sm transition-shadow hover:shadow-md">
      <div className="flex items-start justify-between">
        <div>
          <h3 className="text-base font-semibold text-gray-900">{repo.name}</h3>
          <p className="mt-1 font-mono text-xs text-gray-500">{repo.source_path}</p>
        </div>
        <span className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${cfg.color}`}>
          {cfg.label}
        </span>
      </div>
      <div className="mt-3 flex flex-wrap gap-2 text-xs text-gray-500">
        {repo.language && (
          <span className="rounded bg-gray-100 px-2 py-0.5">{repo.language}</span>
        )}
        <span className="rounded bg-gray-100 px-2 py-0.5">
          分支: {repo.default_branch}
        </span>
      </div>
    </div>
  )
}

function EmptyState({ onImport }: { onImport: () => void }) {
  return (
    <div className="flex flex-col items-center justify-center rounded-lg border-2 border-dashed border-gray-300 p-16 text-center">
      <div className="mb-4 text-5xl">📂</div>
      <h3 className="text-lg font-medium text-gray-900">还没有仓库</h3>
      <p className="mt-1 max-w-md text-sm text-gray-500">
        导入一个本地 Git 仓库，系统会解析代码结构、生成向量索引，让 Agent 可以理解你的代码
      </p>
      <button
        onClick={onImport}
        className="mt-6 rounded-lg bg-blue-600 px-6 py-2.5 text-sm font-medium text-white hover:bg-blue-700 transition-colors"
      >
        导入第一个仓库
      </button>
    </div>
  )
}