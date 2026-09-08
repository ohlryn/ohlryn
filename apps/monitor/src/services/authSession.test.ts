import {
  clearMonitorAccessToken,
  getMonitorAccessToken,
  setMonitorAccessToken,
} from './authSession'

describe('monitor auth session', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })

  it('survives a page refresh in sessionStorage without entering durable connection storage', () => {
    setMonitorAccessToken('canary', 'session-secret')

    expect(getMonitorAccessToken('canary')).toBe('session-secret')
    expect(sessionStorage.getItem('ohlryn-monitor-auth:canary')).toBe('session-secret')
    expect(localStorage.getItem('ohlryn-monitor-auth:canary')).toBeNull()

    clearMonitorAccessToken('canary')
    expect(getMonitorAccessToken('canary')).toBeUndefined()
  })
})
