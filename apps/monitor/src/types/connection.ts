export interface MonitorConnection {
  id: string
  name: string
  baseUrl: string
}

export type NewMonitorConnection = Omit<MonitorConnection, 'id'>
