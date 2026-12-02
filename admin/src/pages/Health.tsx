import { useCallback, useEffect, useState } from 'react'
import { adminFetch } from '../lib/admin-api'

interface WorkerInfo {
  id: string
  last_seen: number
  age_seconds: number
  alive: boolean
}

interface CircuitBreaker {
  service: string
  state: string
  failures: number
  opened_ago: number | null
}

interface HealthData {
  timestamp: number
  workers: WorkerInfo[] | { error: string }
  circuit_breakers: CircuitBreaker[] | { error: string }
  queues: Record<string, number> | { error: string }
  tasks: { processing?: number; queued?: number; failed_1h?: number } | { error: string }
  pg_connections?: number
  redis: { used_mb?: number; max_mb?: number | null } | { error: string }
}

function StatusDot({ ok }: { ok: boolean }) {
  return (
    <span
      className="inline-block h-2.5 w-2.5 rounded-full"
      style={{ backgroundColor: ok ? '#22c55e' : '#ef4444' }}
    />
  )
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-4 shadow-sm">
      <h3 className="mb-3 text-sm font-bold text-gray-800">{title}</h3>
      {children}
    </div>
  )
}

export default function Health() {
  const [data, setData] = useState<HealthData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      setLoading(true)
      const res = await adminFetch('/api/admin/health')
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      setData(await res.json())
      setError('')
    } catch (e) {
      setError(String(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
    const timer = setInterval(load, 10000) // 10秒刷新
    return () => clearInterval(timer)
  }, [load])

  if (loading && !data) return <div className="p-6">加载中...</div>
  if (error && !data) return <div className="p-6 text-red-500">加载失败: {error}</div>

  const workers = Array.isArray(data?.workers) ? data.workers : []
  const breakers = Array.isArray(data?.circuit_breakers) ? data.circuit_breakers : []
  const queues = data?.queues && !('error' in data.queues) ? data.queues as Record<string, number> : {}
  const tasks = data?.tasks && !('error' in data.tasks) ? data.tasks as { processing?: number; queued?: number; failed_1h?: number } : {}
  const redis = data?.redis && !('error' in data.redis) ? data.redis as { used_mb?: number; max_mb?: number | null } : {}

  const allWorkersAlive = workers.length > 0 && workers.every(w => w.alive)
  const anyBreakerOpen = breakers.some(b => b.state === 'OPEN')
  const dlqCount = queues['queue:dlq'] || 0

  return (
    <div className="p-6">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="text-xl font-bold">系统健康</h2>
        <button
          onClick={load}
          className="rounded-lg bg-blue-500 px-4 py-2 text-sm text-white hover:bg-blue-600"
        >
          刷新
        </button>
      </div>

      {/* 总览 */}
      <div className="mb-4 grid grid-cols-2 gap-4 md:grid-cols-4">
        <Card title="Worker">
          <div className="flex items-center gap-2">
            <StatusDot ok={allWorkersAlive} />
            <span className="text-2xl font-bold">{workers.length}</span>
            <span className="text-sm text-gray-500">运行中</span>
          </div>
        </Card>
        <Card title="熔断器">
          <div className="flex items-center gap-2">
            <StatusDot ok={!anyBreakerOpen} />
            <span className="text-2xl font-bold">{breakers.filter(b => b.state === 'OPEN').length}</span>
            <span className="text-sm text-gray-500">熔断中</span>
          </div>
        </Card>
        <Card title="死信队列">
          <div className="flex items-center gap-2">
            <StatusDot ok={dlqCount === 0} />
            <span className="text-2xl font-bold">{dlqCount}</span>
            <span className="text-sm text-gray-500">条</span>
          </div>
        </Card>
        <Card title="处理中任务">
          <div className="flex items-center gap-2">
            <StatusDot ok={(tasks.processing || 0) < 10} />
            <span className="text-2xl font-bold">{tasks.processing || 0}</span>
            <span className="text-sm text-gray-500">个</span>
          </div>
        </Card>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        {/* Worker 心跳 */}
        <Card title="Worker 心跳">
          {workers.length === 0 ? (
            <p className="text-sm text-gray-500">无 Worker 运行</p>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-gray-500">
                  <th className="pb-2">ID</th>
                  <th className="pb-2">状态</th>
                  <th className="pb-2">上次心跳</th>
                </tr>
              </thead>
              <tbody>
                {workers.map(w => (
                  <tr key={w.id} className="border-t">
                    <td className="py-2 font-mono text-xs">{w.id.slice(0, 20)}</td>
                    <td className="py-2">
                      <span className={`rounded px-2 py-0.5 text-xs ${w.alive ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700'}`}>
                        {w.alive ? '存活' : '死亡'}
                      </span>
                    </td>
                    <td className="py-2">{w.age_seconds >= 0 ? `${w.age_seconds}秒前` : '从未'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Card>

        {/* 熔断器 */}
        <Card title="熔断器状态">
          {breakers.length === 0 ? (
            <p className="text-sm text-gray-500">无熔断记录（正常）</p>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-gray-500">
                  <th className="pb-2">服务</th>
                  <th className="pb-2">状态</th>
                  <th className="pb-2">失败数</th>
                </tr>
              </thead>
              <tbody>
                {breakers.map(b => (
                  <tr key={b.service} className="border-t">
                    <td className="py-2 font-mono text-xs">{b.service}</td>
                    <td className="py-2">
                      <span className={`rounded px-2 py-0.5 text-xs ${
                        b.state === 'OPEN' ? 'bg-red-100 text-red-700' :
                        b.state === 'HALF_OPEN' ? 'bg-yellow-100 text-yellow-700' :
                        'bg-green-100 text-green-700'
                      }`}>
                        {b.state}
                      </span>
                    </td>
                    <td className="py-2">{b.failures}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Card>

        {/* 队列深度 */}
        <Card title="队列深度">
          <table className="w-full text-sm">
            <tbody>
              {Object.entries(queues).map(([name, count]) => (
                <tr key={name} className="border-t first:border-0">
                  <td className="py-2 font-mono text-xs">{name}</td>
                  <td className="py-2 text-right font-bold">{count}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="mt-2 text-xs text-gray-500">
            近1小时失败: {tasks.failed_1h || 0} | PG连接: {data?.pg_connections || '-'}
          </div>
        </Card>

        {/* Redis */}
        <Card title="Redis">
          <div className="text-sm">
            <div className="flex justify-between py-1">
              <span className="text-gray-500">已用内存</span>
              <span className="font-bold">{redis.used_mb || '-'} MB</span>
            </div>
            <div className="flex justify-between py-1">
              <span className="text-gray-500">上限</span>
              <span className="font-bold">{redis.max_mb ? `${redis.max_mb} MB` : '无限制'}</span>
            </div>
          </div>
        </Card>
      </div>

      <p className="mt-4 text-xs text-gray-400">每 10 秒自动刷新</p>
    </div>
  )
}
