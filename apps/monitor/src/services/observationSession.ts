import {
  ObservationApiError,
  fetchSnapshot,
  parseStreamMessage,
  websocketUrl,
} from './observationApi'
import {
  initialObservationState,
  transitionObservationState,
  type ObservationEvent,
  type ObservationState,
} from '../state/observationState'
import type { MonitorConnection } from '../types/connection'
import type { Snapshot } from '../types/observation'
import { getMonitorAccessToken, monitorWebSocketProtocols } from './authSession'

export interface WebSocketLike {
  onmessage: ((event: { data: string }) => void) | null
  onclose: ((event: { code: number; reason: string }) => void) | null
  onerror: (() => void) | null
  close: () => void
}

interface ObservationSessionOptions {
  requestSnapshot?: () => Promise<Snapshot>
  createSocket?: (url: string, protocols: string[]) => WebSocketLike
  reconnectDelayMs?: number
  onState: (state: ObservationState) => void
}

const browserSocket = (url: string, protocols: string[]): WebSocketLike =>
  new WebSocket(url, protocols) as unknown as WebSocketLike

export class ObservationSession {
  readonly connection: MonitorConnection
  private readonly requestSnapshot: () => Promise<Snapshot>
  private readonly createSocket: (url: string, protocols: string[]) => WebSocketLike
  private readonly reconnectDelayMs: number
  private readonly onState: (state: ObservationState) => void
  private state = initialObservationState()
  private socket: WebSocketLike | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private stopped = true
  private resyncing = false
  private reconnectAttempt = 0
  private observedRuntimeId: string | null = null

  constructor(connection: MonitorConnection, options: ObservationSessionOptions) {
    this.connection = connection
    this.requestSnapshot = options.requestSnapshot ?? (() => fetchSnapshot(connection))
    this.createSocket = options.createSocket ?? browserSocket
    this.reconnectDelayMs = options.reconnectDelayMs ?? 1_000
    this.onState = options.onState
  }

  async start(): Promise<void> {
    this.stopped = false
    await this.connect()
  }

  stop(): void {
    this.stopped = true
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    if (this.socket !== null) {
      this.closeSocket()
    }
    this.emit({ type: 'disconnect', reason: 'Connection stopped' })
  }

  private emit(event: ObservationEvent): ObservationState {
    this.state = transitionObservationState(this.state, event)
    this.onState(this.state)
    return this.state
  }

  private async connect(): Promise<void> {
    if (this.stopped) return
    this.emit({ type: 'connect' })
    try {
      const snapshot = await this.requestSnapshot()
      if (this.stopped) return
      this.acceptRuntime(snapshot.runtime_id, 'REST snapshot')
      this.emit({ type: 'snapshot', snapshot, receivedAt: new Date().toISOString() })
      this.openSocket()
    } catch (error) {
      this.handleFailure(error)
    }
  }

  private openSocket(): void {
    if (this.stopped) return
    try {
      const socket = this.createSocket(
        websocketUrl(this.connection),
        monitorWebSocketProtocols(getMonitorAccessToken(this.connection.id)),
      )
      this.reconnectAttempt = 0
      this.socket = socket
      socket.onmessage = (event) => this.handleMessage(event.data)
      socket.onerror = () => socket.close()
      socket.onclose = (event) => {
        if (this.socket === socket) this.socket = null
        if (this.stopped || this.state.status === 'incompatible') return
        const authenticationRejected = event.code === 4401
        const originRejected = event.code === 4403
        this.emit({
          type: 'disconnect',
          reason: authenticationRejected
            ? 'Monitor access token is missing or invalid'
            : originRejected
              ? 'This web UI origin is not allowed by the bot server'
            : 'WebSocket disconnected',
        })
        if (authenticationRejected || originRejected) return
        this.scheduleReconnect()
      }
    } catch (error) {
      this.handleFailure(error)
    }
  }

  private handleMessage(data: string): void {
    try {
      const message = parseStreamMessage(JSON.parse(data))
      if (message.type === 'snapshot') {
        this.acceptRuntime(message.snapshot.runtime_id, 'WebSocket snapshot')
        this.emit({
          type: 'snapshot',
          snapshot: message.snapshot,
          receivedAt: new Date().toISOString(),
        })
        return
      }
      this.acceptRuntime(message.runtime_id, 'WebSocket delta')
      const next = this.emit({
        type: 'delta',
        message,
        receivedAt: new Date().toISOString(),
      })
      if (next.resyncRequired) void this.resync()
    } catch (error) {
      this.handleFailure(error)
    }
  }

  private async resync(): Promise<void> {
    if (this.resyncing || this.stopped) return
    this.resyncing = true
    try {
      const snapshot = await this.requestSnapshot()
      if (this.stopped) return
      this.acceptRuntime(snapshot.runtime_id, 'REST resync')
      this.emit({ type: 'snapshot', snapshot, receivedAt: new Date().toISOString() })
    } catch (error) {
      if (error instanceof ObservationApiError && error.kind === 'incompatible') {
        this.closeSocket()
        this.emit({ type: 'incompatible', reason: error.message })
      } else if (error instanceof ObservationApiError && error.kind === 'unauthorized') {
        this.closeSocket()
        this.emit({ type: 'disconnect', reason: error.message })
      } else {
        this.closeSocket()
        this.emit({ type: 'stale', reason: 'REST resync failed' })
        this.scheduleReconnect()
      }
    } finally {
      this.resyncing = false
    }
  }

  private handleFailure(error: unknown): void {
    this.closeSocket()
    if (error instanceof ObservationApiError && error.kind === 'incompatible') {
      this.emit({ type: 'incompatible', reason: error.message })
      return
    }
    const reason = error instanceof Error ? error.message : 'Observation transport failed'
    this.emit({ type: 'disconnect', reason })
    if (error instanceof ObservationApiError && error.kind === 'unauthorized') return
    this.scheduleReconnect()
  }

  private acceptRuntime(runtimeId: string, source: string): void {
    if (this.observedRuntimeId === null) {
      this.observedRuntimeId = runtimeId
      return
    }
    if (runtimeId !== this.observedRuntimeId) {
      throw new ObservationApiError(
        'incompatible',
        `${source} changed runtime ID from ${this.observedRuntimeId} to ${runtimeId}`,
      )
    }
  }

  private closeSocket(): void {
    if (this.socket === null) return
    const socket = this.socket
    this.socket = null
    socket.onclose = null
    socket.onerror = null
    socket.onmessage = null
    socket.close()
  }

  private scheduleReconnect(): void {
    if (this.stopped || this.state.status === 'incompatible' || this.reconnectTimer !== null) {
      return
    }
    const delay = Math.min(this.reconnectDelayMs * 2 ** this.reconnectAttempt, 30_000)
    this.reconnectAttempt += 1
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      void this.connect()
    }, delay)
  }
}
