export function SettingsPage() {
  return (
    <div className="max-w-2xl p-8">
      <h1 className="mb-2 text-2xl font-bold">Settings</h1>
      <p className="mb-6 text-gray-600">Configure models, tools, and privacy.</p>

      <div className="space-y-6">
        <div className="rounded-lg border border-gray-200 p-4">
          <h2 className="mb-3 font-semibold">Model Configuration</h2>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label className="block text-sm font-medium text-gray-700">Provider</label>
              <select className="mt-1 w-full rounded border-gray-300 text-sm">
                <option>fake</option>
                <option>openai</option>
              </select>
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700">Model</label>
              <select className="mt-1 w-full rounded border-gray-300 text-sm">
                <option>fake-deterministic-v1</option>
              </select>
            </div>
          </div>
        </div>

        <div className="rounded-lg border border-gray-200 p-4">
          <h2 className="mb-3 font-semibold">Resource Budgets</h2>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label className="block text-sm font-medium text-gray-700">Max Tokens</label>
              <input
                type="number"
                className="mt-1 w-full rounded border-gray-300 text-sm"
                defaultValue={120000}
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700">Max Tool Calls</label>
              <input
                type="number"
                className="mt-1 w-full rounded border-gray-300 text-sm"
                defaultValue={80}
              />
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700">Max Cost (USD)</label>
              <input
                type="number"
                step="0.01"
                className="mt-1 w-full rounded border-gray-300 text-sm"
                defaultValue={5.0}
              />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}