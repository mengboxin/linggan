/**
 * 用户事件流客户端（Server-Sent Events）
 * - 自动重连
 * - 在 auth token 变化时重建连接
 * - 事件广播到 zustand 通知 store + 业务回调
 * - 鉴权用一次性票据：先 POST /api/events/ticket 换票据（60 秒有效，
 *   仅可用一次），再用票据建流。access token 绝不放进 URL query，
 *   否则会进 nginx 访问日志和浏览器历史。
 */
import { apiUrl, auth } from './auth'
import { useNotificationStore } from './notification-store'

type Listener = (data: unknown) => void

export class EventStreamClient {
  private es: EventSource | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private listeners = new Map<string, Set<Listener>>()
  private currentToken: string | null = null
  private startPromise: Promise<void> | null = null

  /** 启动或重启事件流（token 变化时自动重连）。并发调用共用同一次启动。 */
  start(): Promise<void> {
    if (this.startPromise) return this.startPromise
    this.startPromise = this._start().finally(() => {
      this.startPromise = null
    })
    return this.startPromise
  }

  private async _start(): Promise<void> {
    const token = auth.getAccessToken()
    if (!token) {
      this.stop()
      return
    }
    if (token === this.currentToken && this.es && this.es.readyState !== EventSource.CLOSED) {
      return
    }
    this.stop()
    this.currentToken = token

    // 先换一次性票据，再建流
    let ticket: string | null = null
    try {
      const res = await auth.fetchWithAuth(apiUrl('/api/events/ticket'), { method: 'POST' })
      if (!res.ok) return
      const data = (await res.json()) as { ticket?: unknown }
      ticket = typeof data?.ticket === 'string' ? data.ticket : null
    } catch {
      return
    }
    // 换票期间被 stop() 过，丢弃这次结果
    if (!ticket || token !== this.currentToken) return

    const url = apiUrl(`/api/events/stream?ticket=${encodeURIComponent(ticket)}`)
    try {
      this.es = new EventSource(url)
    } catch {
      return
    }

    // 标准 message 事件
    this.es.addEventListener('connected', (e) => this.dispatch('connected', parseData(e)))
    this.es.addEventListener('ping', () => { /* 心跳，忽略 */ })
    this.es.addEventListener('payment_success', (e) => {
      const data = parseData(e) as { order_no?: string; credits?: number; amount_yuan?: number }
      useNotificationStore.getState().add({
        type: 'payment_success',
        title: '充值成功',
        message: `已到账 ${data.credits ?? 0} 积分${data.amount_yuan ? `（¥${data.amount_yuan}）` : ''}`,
      })
      this.dispatch('payment_success', data)
    })
    this.es.addEventListener('task_complete', (e) => {
      const data = parseData(e) as { task_id?: string; cost?: number; model_name?: string }
      // 任务完成不强打通知（避免噪音），只分发事件让页面自己处理刷新
      this.dispatch('task_complete', data)
    })
    this.es.addEventListener('task_progress', (e) => {
      this.dispatch('task_progress', parseData(e))
    })
    this.es.addEventListener('task_failed', (e) => {
      this.dispatch('task_failed', parseData(e))
    })
    this.es.addEventListener('job_update', (e) => {
      this.dispatch('job_update', parseData(e))
    })
    this.es.addEventListener('balance_update', (e) => {
      this.dispatch('balance_update', parseData(e))
    })

    this.es.onerror = () => {
      // 票据一次性：浏览器原生重连会复用已作废的票据，必须关掉当前
      // 连接、拿新票据手动重连
      this.es?.close()
      this.es = null
      this.scheduleReconnect()
    }
  }

  stop() {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    if (this.es) {
      try { this.es.close() } catch { /* ignore */ }
      this.es = null
    }
    this.currentToken = null
  }

  private scheduleReconnect() {
    if (this.reconnectTimer) return
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      this.start()
    }, 3000)
  }

  /** 订阅自定义事件 */
  on(event: string, listener: Listener): () => void {
    if (!this.listeners.has(event)) this.listeners.set(event, new Set())
    this.listeners.get(event)!.add(listener)
    return () => this.listeners.get(event)?.delete(listener)
  }

  private dispatch(event: string, data: unknown) {
    this.listeners.get(event)?.forEach(fn => {
      try { fn(data) } catch (e) { console.warn('event listener error', e) }
    })
  }
}

function parseData(e: MessageEvent): unknown {
  try { return JSON.parse(e.data) } catch { return e.data }
}

export const eventStream = new EventStreamClient()
