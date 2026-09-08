const keyFor = (connectionId: string): string => `ohlryn-monitor-auth:${connectionId}`

export const getMonitorAccessToken = (connectionId: string): string | undefined =>
  sessionStorage.getItem(keyFor(connectionId)) ?? undefined

export const setMonitorAccessToken = (connectionId: string, token: string): void => {
  if (token) sessionStorage.setItem(keyFor(connectionId), token)
  else sessionStorage.removeItem(keyFor(connectionId))
}

export const clearMonitorAccessToken = (connectionId: string): void => {
  sessionStorage.removeItem(keyFor(connectionId))
}

export const monitorWebSocketProtocols = (token: string | undefined): string[] => {
  if (!token) return ['ohlryn.monitor.v1']
  const bytes = new TextEncoder().encode(token)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  const encoded = btoa(binary).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '')
  return ['ohlryn.monitor.v1', `ohlryn.auth.${encoded}`]
}
