import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

const chartMocks = vi.hoisted(() => ({
  setData: vi.fn(),
  addSeries: vi.fn(() => ({ setData: chartMocks.setData, applyOptions: vi.fn(), priceScale: () => ({ applyOptions: vi.fn() }) })),
  fitContent: vi.fn(),
  remove: vi.fn(),
  setMarkers: vi.fn(),
  markerCalls: [] as Array<Array<{ id?: string; text?: string }>>,
  logicalRangeHandlers: [] as Array<(range: { from: number; to: number } | null) => void>,
  rangeHandlers: [] as Array<(range: { from: number; to: number } | null) => void>,
  setVisibleRange: vi.fn(),
  setVisibleLogicalRange: vi.fn(),
  visibleRange: null as { from: number; to: number } | null,
  clickHandlers: [] as Array<(event: { hoveredObjectId?: string; time?: number }) => void>,
  crosshairHandlers: [] as Array<(event: { time?: number }) => void>,
  setCrosshairPosition: vi.fn(),
  clearCrosshairPosition: vi.fn(),
  chartOptions: [] as Array<{
    autoSize?: boolean
    timeScale?: {
      tickMarkFormatter?: (time: number, type: number) => string
      rightOffset?: number
      fixRightEdge?: boolean
    }
  }>,
}))

vi.mock('lightweight-charts', () => ({
  AreaSeries: 'AreaSeries',
  CandlestickSeries: 'CandlestickSeries',
  HistogramSeries: 'HistogramSeries',
  LineSeries: 'LineSeries',
  LineType: { Simple: 0, WithSteps: 1 },
  TickMarkType: { Year: 0, Month: 1, DayOfMonth: 2, Time: 3, TimeWithSeconds: 4 },
  ColorType: { Solid: 'solid' },
  createChart: vi.fn((_container, options) => {
    chartMocks.chartOptions.push(options)
    let localRangeHandler: ((range: { from: number; to: number } | null) => void) | null = null
    let localCrosshairHandler: ((event: { time?: number }) => void) | null = null
    return ({
    addSeries: chartMocks.addSeries,
    applyOptions: vi.fn((options) => chartMocks.chartOptions.push(options)),
    removeSeries: vi.fn(),
    panes: () => [{ setPreserveEmptyPane: vi.fn() }],
    timeScale: () => ({
      fitContent: chartMocks.fitContent,
      subscribeVisibleLogicalRangeChange: vi.fn((handler) => chartMocks.logicalRangeHandlers.push(handler)),
      unsubscribeVisibleLogicalRangeChange: vi.fn((handler) => {
        const index = chartMocks.logicalRangeHandlers.indexOf(handler)
        if (index >= 0) chartMocks.logicalRangeHandlers.splice(index, 1)
      }),
      subscribeVisibleTimeRangeChange: vi.fn((handler) => { localRangeHandler = handler; chartMocks.rangeHandlers.push(handler) }),
      unsubscribeVisibleTimeRangeChange: vi.fn((handler) => {
        if (localRangeHandler === handler) localRangeHandler = null
        const index = chartMocks.rangeHandlers.indexOf(handler)
        if (index >= 0) chartMocks.rangeHandlers.splice(index, 1)
      }),
      setVisibleRange: chartMocks.setVisibleRange,
      setVisibleLogicalRange: chartMocks.setVisibleLogicalRange,
      getVisibleLogicalRange: vi.fn(() => null),
      getVisibleRange: vi.fn(() => chartMocks.visibleRange),
    }),
    subscribeClick: vi.fn((handler) => chartMocks.clickHandlers.push(handler)),
    unsubscribeClick: vi.fn(),
    subscribeCrosshairMove: vi.fn((handler) => { localCrosshairHandler = handler; chartMocks.crosshairHandlers.push(handler) }),
    unsubscribeCrosshairMove: vi.fn((handler) => {
      if (localCrosshairHandler === handler) localCrosshairHandler = null
      const index = chartMocks.crosshairHandlers.indexOf(handler)
      if (index >= 0) chartMocks.crosshairHandlers.splice(index, 1)
    }),
    setCrosshairPosition: chartMocks.setCrosshairPosition,
    clearCrosshairPosition: chartMocks.clearCrosshairPosition,
    remove: chartMocks.remove,
    })
  }),
  createSeriesMarkers: vi.fn((_series, markers) => {
    chartMocks.markerCalls.push(markers)
    return { setMarkers: chartMocks.setMarkers }
  }),
}))

import App from './App'

const responses = {
  manifest: {
    run_id: 'bt_20260823T093000Z_deadbeef',
    engine: 'python',
    start_date: '2026-08-01',
    end_date: '2026-08-23',
    pairs: ['BTC/USDT:USDT', 'ETH/USDT:USDT'],
    strategies: ['alpha', 'beta'],
    pair_strategies: [
      { pair: 'BTC/USDT:USDT', strategy: 'alpha' },
      { pair: 'ETH/USDT:USDT', strategy: 'beta' },
    ],
  },
  summary: {
    roi: 12.5,
    cagr: 18.2,
    mdd: -7.4,
    lowest_mdd: -9.1,
    trade_mdd: -4.2,
    win_rate: 56.0,
    trade_count: 1,
    yearly_r_multiple: 2.4,
    mean_r_multiple: 0.8,
    profit_factor: 1.7,
    total_commission: 4.0,
    total_funding_fee: 1.0,
    market_in_time: 55.01,
    max_underwater_days: 190,
    pair_stats: {
      'BTC/USDT:USDT': { trade_count: 1, win_rate: 56, pnl: 25, profit_factor: 1.7, long_pnl: 25, short_pnl: 0 },
    },
    strategy_stats: {
      alpha: { trade_count: 1, win_rate: 56, pnl: 25, profit_factor: 1.7, long_pnl: 25, short_pnl: 0 },
    },
  },
  equity: [
    { timestamp: '2026-08-01T00:00:00Z', equity: 1000 },
    { timestamp: '2026-08-01T00:00:00Z', equity: 1001 },
    { timestamp: '2026-08-23T00:00:00Z', equity: 1125 },
  ],
  trades: {
    data: [{
      pair: 'BTC/USDT:USDT',
      side: 'long',
      entry_date: '2026-08-02T00:00:00Z',
      exit_date: '2026-08-03T00:00:00Z',
      pnl: 25,
      pnl_pct: 2.5,
      strategy_id: 'alpha',
    }],
    total: 1,
    offset: 0,
    limit: 25,
  },
  periods: [
    { period: '2026-08-01', return_pct: 2.5, trade_count: 1, win_rate_pct: 100, cost: 1.5 },
  ],
  'yearly-detail': [{
    period: '2026', return_pct: 12.5, long_return_pct: 18.2, short_return_pct: -5.7,
    mdd_pct: -7.4, lowest_mdd_pct: -8.1, trade_mdd_pct: -6.3,
    trade_count: 10, win_rate_pct: 60, long_trade_count: 6, long_win_rate_pct: 66.67,
    short_trade_count: 4, short_win_rate_pct: 50,
  }],
  candles: {
    pair: 'BTC/USDT:USDT',
    strategy: 'alpha',
    timeframe: '1h',
    charts: { main_plot: { ema: { color: '#123456', width: 3 } }, sub_plots: {} },
    data: [
      { timestamp: '2026-08-01T00:00:00Z', open: 100, high: 102, low: 99, close: 101, volume: 1 },
    ],
    has_more: false,
    next_before: null,
    trade_summary: { trade_count: 1, win_rate_pct: 100, total_pnl: 25, total_pnl_pct: 2.5 },
    trades: [
      {
        pair: 'BTC/USDT:USDT', strategy_id: 'alpha', side: 'long',
        entry_date: '2026-08-02T00:00:00Z', exit_date: '2026-08-03T00:00:00Z',
        entry_price: 100, exit_price: 102.5, pnl: 25, pnl_pct: 2.5,
        stake_amount: 200, entry_equity: 1000,
        r_multiple: 1.8, total_cost: 1.5, commission: 1.2, funding_fee: 0.3,
        orders: [
          { order_id: 'open-1', timestamp: '2026-08-02T00:00:00Z', position_effect: 'OPEN', side: 'LONG', price: 100, avg_price: 100, amount: 2, stake_amount: 200, fees: 0.4, slippage: 0.1, realized_pnl: 0 },
          { order_id: 'add-1', timestamp: '2026-08-02T01:00:00Z', position_effect: 'ADD', side: 'LONG', price: 100.95, avg_price: 101, amount: 1, stake_amount: 101, fees: 0.2, slippage: 0.05, realized_pnl: 0 },
          { order_id: 'reduce-1', timestamp: '2026-08-02T02:00:00Z', position_effect: 'REDUCE', side: 'LONG', price: 102, avg_price: 102, amount: 1, stake_amount: 102, fees: 0.2, slippage: 0.05, realized_pnl: 2 },
          { order_id: 'close-1', timestamp: '2026-08-03T00:00:00Z', position_effect: 'CLOSE', side: 'LONG', price: 102.5, avg_price: 102.5, amount: 2, stake_amount: 205, fees: 0.4, slippage: 0.1, realized_pnl: 23 },
        ],
      },
    ],
  },
  mdd: {
    mode: 'equity',
    resolution: 'raw',
    max_drawdown_pct: -7.4,
    points: [{ timestamp: '2026-08-01T00:00:00Z', value: 1000, hwm: 1080, drawdown_pct: -7.4 }],
    periods: [
      { start: '2026-08-01T00:00:00Z', trough: '2026-08-02T00:00:00Z', recovery: '2026-08-04T00:00:00Z', drawdown_pct: -7.4, duration_days: 3 },
      { start: '2026-08-10T00:00:00Z', trough: '2026-08-11T00:00:00Z', recovery: null, drawdown_pct: -3.2, duration_days: 13 },
    ],
  },
}

beforeEach(() => {
  vi.stubGlobal('IntersectionObserver', class {
    private callback: IntersectionObserverCallback
    constructor(callback: IntersectionObserverCallback) { this.callback = callback }
    observe = (target: Element) => this.callback([{ isIntersecting: true, target } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
    disconnect = vi.fn()
    unobserve = vi.fn()
    takeRecords = () => []
    root = null
    rootMargin = '0px'
    thresholds = [0]
  })
  window.history.replaceState(null, '', '/')
  chartMocks.setData.mockClear()
  chartMocks.addSeries.mockClear()
  chartMocks.remove.mockClear()
  chartMocks.rangeHandlers.length = 0
  chartMocks.logicalRangeHandlers.length = 0
  chartMocks.setVisibleRange.mockClear()
  chartMocks.setVisibleLogicalRange.mockReset()
  chartMocks.visibleRange = null
  chartMocks.clickHandlers.length = 0
  chartMocks.crosshairHandlers.length = 0
  chartMocks.setCrosshairPosition.mockClear()
  chartMocks.clearCrosshairPosition.mockClear()
  chartMocks.fitContent.mockReset()
  chartMocks.markerCalls.length = 0
  chartMocks.setMarkers.mockImplementation((markers) => chartMocks.markerCalls.push(markers))
  chartMocks.chartOptions.length = 0
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
      return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
    }),
  )
})

it('loads one run Overview with summary, integrated risk chart, and trades', async () => {
  render(<App />)

  expect(screen.getByRole('status')).toHaveTextContent('Loading report')
  expect(await screen.findByText('bt_20260823T093000Z_deadbeef')).toBeInTheDocument()
  expect(screen.getAllByText('12.50%')[0]).toBeInTheDocument()
  expect(screen.getByText('2.40R')).toHaveClass('positive')
  expect(screen.getAllByText('-7.40%')[0]).toHaveClass('warning')
  expect(screen.getByRole('row', { name: /BTC\/USDT:USDT alpha long/ })).toBeInTheDocument()
  await waitFor(() => {
    expect(chartMocks.setData).toHaveBeenCalledWith([{ time: 1785542400, value: 1000 }])
  })
})

it('organizes the Overview as a compact table-first performance report', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input))
      const name = url.pathname.split('/').at(-1) ?? ''
      const body = name === 'yearly-detail'
        ? [{
            period: '2026', return_pct: 12.5, long_return_pct: 18.2, short_return_pct: -5.7,
            mdd_pct: -7.4, lowest_mdd_pct: -8.1, trade_mdd_pct: -6.3,
            trade_count: 10, win_rate_pct: 60, long_trade_count: 6, long_win_rate_pct: 66.67,
            short_trade_count: 4, short_win_rate_pct: 50, cost: 5,
          }]
        : responses[name as keyof typeof responses]
      return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
    }),
  )

  render(<App />)

  expect(await screen.findByRole('table', { name: 'Performance summary' })).toBeInTheDocument()
  expect(screen.getByRole('row', { name: /Return ROI 12.50% CAGR 18.20%/ })).toBeInTheDocument()
  expect(screen.getByRole('row', { name: /Exposure Market in time 55.01%/ })).toBeInTheDocument()
  expect(screen.getByRole('row', { name: /Calmar 2.46x/ })).toBeInTheDocument()
  expect(screen.getByRole('table', { name: 'Yearly performance' })).toHaveTextContent('2026')
  expect(screen.getByRole('table', { name: 'Yearly performance' })).toHaveTextContent('L.MDD')
  expect(screen.getByRole('row', { name: /2026 12.50% 18.20% -5.70% -7.40% -8.10% -6.30% 10 60.00% 6 66.67% 4 50.00%/ })).toBeInTheDocument()
  expect(screen.getByRole('table', { name: 'Pair performance' })).toHaveTextContent('BTC/USDT:USDT')
  expect(screen.getByRole('table', { name: 'Strategy performance' })).toHaveTextContent('alpha')
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/yearly-detail'))
})

it('lets report charts track the available screen width', async () => {
  render(<App />)
  await screen.findByRole('heading', { name: 'MDD Analysis' })
  await waitFor(() => expect(chartMocks.chartOptions.length).toBeGreaterThanOrEqual(1))
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })

  await waitFor(() => expect(chartMocks.chartOptions.length).toBeGreaterThanOrEqual(3))
  expect(chartMocks.chartOptions.every((options) => options.autoSize === true)).toBe(true)
})

it('keeps future space available past the last strategy candle', async () => {
  render(<App />)
  await screen.findByRole('heading', { name: 'MDD Analysis' })
  await waitFor(() => expect(chartMocks.chartOptions.length).toBeGreaterThanOrEqual(1))
  const overviewChartCount = chartMocks.chartOptions.length

  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })
  await waitFor(() => expect(chartMocks.chartOptions.length).toBeGreaterThanOrEqual(overviewChartCount + 2))

  expect(chartMocks.chartOptions.slice(overviewChartCount)).toEqual(expect.arrayContaining([
    expect.objectContaining({
      timeScale: expect.objectContaining({ rightOffset: 12, fixRightEdge: false }),
    }),
  ]))
  expect(chartMocks.chartOptions.slice(overviewChartCount).every((options) =>
    options.timeScale?.rightOffset === 12 && options.timeScale?.fixRightEdge === false,
  )).toBe(true)
  const candleData = chartMocks.setData.mock.calls
    .map(([points]) => points as Array<{ time: number; open?: number }>)
    .find((points) => points.some((point) => point.open !== undefined) && points.at(-1)?.open === undefined)
  expect(candleData).toBeDefined()
  expect(candleData!.at(-1)!.time).toBeGreaterThan(1785632400)
})

it('keeps chart height bounded and lets the user drag a resize handle', async () => {
  render(<App />)
  const mddHandle = await screen.findByRole('separator', { name: 'Resize MDD chart' })
  expect(mddHandle.parentElement).toHaveStyle({ width: '100%', minWidth: '0' })
  expect(mddHandle).toHaveAttribute('aria-valuenow', '380')

  fireEvent.pointerDown(mddHandle, { clientY: 100 })
  fireEvent.pointerMove(window, { clientY: 180 })
  fireEvent.pointerUp(window)
  expect(mddHandle).toHaveAttribute('aria-valuenow', '460')
  fireEvent.keyDown(mddHandle, { key: 'ArrowUp' })
  expect(mddHandle).toHaveAttribute('aria-valuenow', '420')
  fireEvent.pointerDown(mddHandle, { clientY: 0 })
  fireEvent.pointerMove(window, { clientY: 2000 })
  fireEvent.pointerUp(window)
  expect(mddHandle).toHaveAttribute('aria-valuenow', '900')
  fireEvent.keyDown(mddHandle, { key: 'ArrowDown' })
  expect(mddHandle).toHaveAttribute('aria-valuenow', '900')

  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  const strategyHandle = await screen.findByRole('separator', { name: 'Resize BTC/USDT:USDT-alpha chart' })
  expect(strategyHandle.parentElement).toHaveStyle({ width: '100%', minWidth: '0' })
  expect(strategyHandle).toHaveAttribute('aria-valuenow', '420')
  fireEvent.pointerDown(strategyHandle, { clientY: 300 })
  fireEvent.pointerMove(window, { clientY: 0 })
  fireEvent.pointerUp(window)
  expect(strategyHandle).toHaveAttribute('aria-valuenow', '280')
})

it('opens the return calendar in monthly view by default', async () => {
  render(<App />)

  const monthly = await screen.findByRole('button', { name: 'Monthly' })
  expect(monthly).toHaveClass('active')
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('period=monthly')))
})

it('keeps the current report mounted while switching the performance period', async () => {
  let resolveWeekly: ((value: { ok: boolean; json: () => Promise<typeof responses.periods> }) => void) | undefined
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'periods' && url.searchParams.get('period') === 'weekly') {
      return new Promise((resolve) => { resolveWeekly = resolve })
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  }))
  render(<App />)
  await screen.findByRole('table', { name: 'Monthly returns' })

  fireEvent.click(screen.getByRole('button', { name: 'Weekly' }))

  expect(screen.getByRole('table', { name: 'Performance summary' })).toBeInTheDocument()
  expect(screen.getByRole('table', { name: 'Monthly returns' })).toBeInTheDocument()
  expect(screen.getByRole('status', { name: 'Updating report' })).toBeInTheDocument()

  resolveWeekly?.({ ok: true, json: () => Promise.resolve(responses.periods) })
  expect(await screen.findByRole('table', { name: 'Weekly returns' })).toBeInTheDocument()
})

it('keeps the committed report scope visible while a filter replay is pending', async () => {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (url.searchParams.has('pairs')) return new Promise(() => {})
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  }))
  render(<App />)
  expect(await screen.findByRole('region', { name: 'Active report scope' })).toHaveTextContent('Canonical portfolio')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' }))

  expect(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' })).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByRole('region', { name: 'Active report scope' })).toHaveTextContent('Canonical portfolio')
  expect(screen.getByRole('region', { name: 'Active report scope' })).toHaveTextContent('All pairs')
  const filteredMddRequests = vi.mocked(fetch).mock.calls.filter(([input]) => {
    const url = new URL(String(input))
    return url.pathname.endsWith('/mdd') && url.searchParams.has('pairs')
  })
  expect(filteredMddRequests).toHaveLength(0)
})

it('keeps the committed trade page visible while the next page is pending', async () => {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'trades' && url.searchParams.get('offset') === '25') return new Promise(() => {})
    const body = name === 'trades' ? { ...responses.trades, total: 50 } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  const next = await screen.findByRole('button', { name: 'Next trade page' })
  expect(screen.getByText('1–25 / 50')).toBeInTheDocument()

  fireEvent.click(next)

  expect(screen.getByText('1–25 / 50')).toBeInTheDocument()
  expect(screen.getByRole('status', { name: 'Updating report' })).toBeInTheDocument()
})

it('preserves the MDD panel footprint while a committed filter MDD is pending', async () => {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'mdd' && url.searchParams.has('pairs')) return new Promise(() => {})
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  }))
  const { container } = render(<App />)
  await screen.findByLabelText('Asset value and drawdown chart')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' }))
  await waitFor(() => expect(screen.getByRole('region', { name: 'Active report scope' })).toHaveTextContent('Selected trade ledger'))

  const panel = container.querySelector('.mdd-panel.pending')
  expect(panel).toHaveAttribute('aria-busy', 'true')
  expect(within(panel as HTMLElement).getByLabelText('Asset value and drawdown chart')).toBeInTheDocument()
})

it('keeps time-axis labels within the chart overlap limit', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  await screen.findByText('Max drawdown')
  await waitFor(() => expect(chartMocks.chartOptions.length).toBeGreaterThan(0))
  const formatter = chartMocks.chartOptions.find((options) => options.timeScale?.tickMarkFormatter)?.timeScale?.tickMarkFormatter

  expect(formatter).toBeTypeOf('function')
  expect([0, 1, 2, 3, 4].map((type) => formatter!(1787443200, type))).toEqual(['2026', 'Aug', '08-23', '00:00', '00:00:00'])
  expect([0, 1, 2, 3, 4].every((type) => formatter!(1787443200, type).length <= 8)).toBe(true)
})

it('shows a report-level error instead of a partial Overview', async () => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('artifact unavailable'))))

  render(<App />)

  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load report')
  expect(screen.getByRole('alert')).toHaveTextContent('artifact unavailable')
  expect(screen.queryByRole('table')).not.toBeInTheDocument()
})

it('shows an explicit empty trade state for a completed run without trades', async () => {
  const emptyResponses = { ...responses, summary: { trade_count: 0 }, equity: [], trades: { data: [], total: 0, offset: 0, limit: 25 } }
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const endpoint = String(input).split('/').at(-1) as keyof typeof emptyResponses
      const name = endpoint.split('?')[0] as keyof typeof emptyResponses
      return Promise.resolve({ ok: true, json: () => Promise.resolve(emptyResponses[name]) })
    }),
  )

  render(<App />)

  expect(await screen.findByText('No trades in this run.')).toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: 'Equity curve' })).not.toBeInTheDocument()
})

it('provides Overview risk analysis and a Strategy Chart tab with shared filters', async () => {
  render(<App />)

  expect(await screen.findByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true')
  expect(screen.getByRole('button', { name: 'Daily' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' })).toHaveAttribute('aria-pressed', 'false')
  expect(screen.getByRole('button', { name: 'Toggle strategy alpha' })).toHaveAttribute('aria-pressed', 'false')
  expect(screen.queryByRole('tab', { name: 'MDD Analysis' })).not.toBeInTheDocument()
  expect(await screen.findByText('Max drawdown')).toBeInTheDocument()
  expect(screen.getByRole('combobox', { name: 'MDD mode' })).toBeInTheDocument()
  expect(screen.getByRole('combobox', { name: 'Resolution' })).toBeInTheDocument()

  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  expect(await screen.findByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })).toBeInTheDocument()
  expect(screen.getAllByText('Order markers · click for details')).toHaveLength(2)
})

it('shows terminal-style monthly returns for every year and weekly returns as a detail table', async () => {
  const monthly = [
    { period: '2020-01', return_pct: 10, trade_count: 2, win_rate_pct: 50, cost: 3 },
    { period: '2020-02', return_pct: -10, trade_count: 3, win_rate_pct: 66.67, cost: 4 },
    ...Array.from({ length: 6 }, (_, index) => ({
      period: `${2021 + index}-01`, return_pct: index + 1, trade_count: 1, win_rate_pct: 50, cost: 1,
    })),
  ]
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input))
      const name = url.pathname.split('/').at(-1) as keyof typeof responses
      if (name === 'periods' && url.searchParams.get('period') === 'weekly') {
        return Promise.resolve({ ok: true, json: () => Promise.resolve([{ period: '2026-W14', return_pct: 1.2, trade_count: 1, win_rate_pct: 100, cost: 1 }]) })
      }
      if (name === 'periods' && url.searchParams.get('period') === 'monthly') {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(monthly) })
      }
      if (name === 'periods' && url.searchParams.get('period') === 'yearly') {
        return Promise.resolve({ ok: true, json: () => Promise.resolve([{ period: '2026', return_pct: 7.5, trade_count: 8, win_rate_pct: 62.5, cost: 4 }]) })
      }
      if (name === 'periods' && url.searchParams.get('period') === 'daily') {
        return Promise.resolve({ ok: true, json: () => Promise.resolve([
          { period: '2026-01-05', return_pct: 1, trade_count: 1, win_rate_pct: 100, cost: 1 },
          { period: '2026-02-05', return_pct: 2, trade_count: 2, win_rate_pct: 50, cost: 2 },
        ]) })
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
    }),
  )
  const { container } = render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  fireEvent.click(screen.getByRole('button', { name: 'Weekly' }))
  const weeklyTable = await screen.findByRole('table', { name: 'Weekly returns' })
  expect(within(weeklyTable).getByRole('row', { name: /2026-03-30 – 2026-04-05 1.20% 1 100.00% 1/ })).toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: 'Monthly' }))
  const monthlyTable = await screen.findByRole('table', { name: 'Monthly returns' })
  expect(within(monthlyTable).getByRole('columnheader', { name: 'Annual' })).toBeInTheDocument()
  expect(within(monthlyTable).getByRole('columnheader', { name: 'Jan' })).toBeInTheDocument()
  const rows = within(monthlyTable).getAllByRole('row')
  expect(rows[1]).toHaveTextContent('2020-1.00%10.00%-10.00%')
  expect(rows.at(-1)).toHaveTextContent('20266.00%6.00%')
  const januaryDetail = within(monthlyTable).getByRole('button', { name: '2020-01: Return 10.00% · Trades 2 · Win rate 50.00% · Costs 3' })
  januaryDetail.focus()
  expect(januaryDetail).toHaveFocus()
  expect(januaryDetail).toHaveAttribute('data-details', 'Return 10.00% · Trades 2 · Win rate 50.00% · Costs 3')
  expect(container.querySelector('.monthly-year-card')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Previous return page' })).not.toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: 'Daily' }))
  const dailyTable = await screen.findByRole('table', { name: 'Daily returns' })
  expect(dailyTable).toHaveTextContent('2026-02-05')
  fireEvent.click(screen.getByRole('button', { name: 'Previous return page' }))
  await waitFor(() => expect(screen.getByRole('table', { name: 'Daily returns' })).toHaveTextContent('2026-01-05'))
  fireEvent.click(screen.getByRole('button', { name: 'Yearly' }))
  expect(await screen.findByRole('table', { name: 'Yearly returns' })).toHaveTextContent('7.50%')
})

it('places period performance before the integrated MDD analysis', async () => {
  render(<App />)
  const returns = await screen.findByRole('heading', { name: 'Return calendar' })
  const risk = screen.getByRole('heading', { name: 'MDD Analysis' })

  expect(returns.compareDocumentPosition(risk) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

it('uses the MDD asset path as the single full-width equity surface', async () => {
  const fetchMock = vi.mocked(fetch)
  render(<App />)
  expect(await screen.findByRole('heading', { name: 'MDD Analysis' })).toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: 'Equity curve' })).not.toBeInTheDocument()
  expect(fetchMock.mock.calls.some(([url]) => new URL(String(url)).pathname.endsWith('/equity'))).toBe(false)
})

it('stores pair and strategy multi-filter selection in the URL and refetches scoped data', async () => {
  const fetchMock = vi.mocked(fetch)
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' }))
  fireEvent.click(screen.getByRole('button', { name: 'Toggle strategy alpha' }))

  await waitFor(() => {
    expect(window.location.search).toContain('pairs=BTC%2FUSDT%3AUSDT')
    expect(window.location.search).toContain('strategies=alpha')
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('api/mdd?') && String(url).includes('pairs='))).toBe(true)
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('api/summary?') && String(url).includes('pairs='))).toBe(true)
  })
})

it('shows the active replay scope and the strategy-filtered summary', async () => {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'summary' && url.searchParams.get('strategies') === 'alpha'
      ? { ...responses.summary, roi: 77, trade_count: 9 }
      : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle strategy alpha' }))

  expect(await screen.findByText('77.00%')).toBeInTheDocument()
  expect(screen.getByLabelText('Active report scope')).toHaveTextContent('Selected trade ledger')
  expect(screen.getByLabelText('Active report scope')).toHaveTextContent('1 strategy')
  expect(screen.getByLabelText('Active report scope')).toHaveTextContent('1 matching chart')
})

it('normalizes every individually selected filter option back to All', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle strategy alpha' }))
  await waitFor(() => expect(window.location.search).toContain('strategies=alpha'))
  fireEvent.click(screen.getByRole('button', { name: 'Toggle strategy beta' }))

  await waitFor(() => expect(window.location.search).not.toContain('strategies='))
  expect(screen.getByRole('button', { name: 'All strategies' })).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByRole('button', { name: 'Toggle strategy alpha' })).toHaveAttribute('aria-pressed', 'false')
  expect(screen.getByRole('button', { name: 'Toggle strategy beta' })).toHaveAttribute('aria-pressed', 'false')
})

it('does not issue an unfiltered summary request when filters are restored from the URL', async () => {
  window.history.replaceState(null, '', '/?pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const fetchMock = vi.mocked(fetch)

  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  const summaryUrls = fetchMock.mock.calls
    .map(([url]) => new URL(String(url)))
    .filter((url) => url.pathname.endsWith('/summary'))
  expect(summaryUrls).not.toHaveLength(0)
  expect(summaryUrls.every((url) => url.searchParams.get('pairs') === 'BTC/USDT:USDT')).toBe(true)
  expect(summaryUrls.every((url) => url.searchParams.get('strategies') === 'alpha')).toBe(true)
})

it('restores the current tab and display timezone from the URL', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&tz=Asia%2FSeoul')
  render(<App />)

  expect(await screen.findByRole('tab', { name: 'Strategy Chart' })).toHaveAttribute('aria-selected', 'true')
  expect(screen.getByRole('combobox', { name: 'Display timezone' })).toHaveValue('Asia/Seoul')
})

it('links real time ranges without delayed follower echoes and hands control to the next dragged chart', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })
  await waitFor(() => expect(chartMocks.rangeHandlers).toHaveLength(2))

  const range = { from: 1785542400, to: 1787443200 }
  chartMocks.setVisibleRange.mockImplementationOnce(() => {
    window.setTimeout(() => chartMocks.rangeHandlers[1]?.({ from: 1785543300, to: 1787444100 }), 75)
  })
  act(() => chartMocks.rangeHandlers[0](range))

  await waitFor(() => expect(chartMocks.setVisibleRange).toHaveBeenCalledWith(range))
  await act(async () => { await new Promise((resolve) => window.setTimeout(resolve, 100)) })
  expect(window.location.search).toContain('from=1785542400')
  expect(window.location.search).toContain('to=1787443200')
  expect(chartMocks.setVisibleRange).toHaveBeenCalledTimes(1)

  const followerRange = { from: 1787443200, to: 1789344000 }
  const followerChart = screen.getByRole('heading', { name: /ETH\/USDT:USDT · beta/ }).closest('.strategy-panel')?.querySelector('.candle-chart')
  expect(followerChart).toBeInTheDocument()
  fireEvent.pointerDown(followerChart!)
  act(() => chartMocks.rangeHandlers[1](followerRange))
  expect(chartMocks.setVisibleRange).toHaveBeenCalledWith(followerRange)
  expect(window.location.search).toContain('to=1789344000')
})

it('preserves the visible zoom span while panning and allows wheel zoom to replace it', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  chartMocks.visibleRange = { from: 1785542400, to: 1787443200 }
  render(<App />)
  const chart = await screen.findByLabelText('BTC/USDT:USDT strategy chart')
  await waitFor(() => expect(chartMocks.rangeHandlers).toHaveLength(1))

  fireEvent.pointerDown(chart)
  act(() => chartMocks.rangeHandlers[0]({ from: 1786000000, to: 1786500000 }))

  let params = new URLSearchParams(window.location.search)
  expect(Number(params.get('to')) - Number(params.get('from'))).toBe(1900800)

  fireEvent.wheel(chart, { deltaX: 120 })
  act(() => chartMocks.rangeHandlers[0]({ from: 1786100000, to: 1786600000 }))

  params = new URLSearchParams(window.location.search)
  expect(Number(params.get('to')) - Number(params.get('from'))).toBe(1900800)

  fireEvent.wheel(chart, { deltaY: 120 })
  act(() => chartMocks.rangeHandlers[0]({ from: 1786100000, to: 1786600000 }))

  params = new URLSearchParams(window.location.search)
  expect(Number(params.get('to')) - Number(params.get('from'))).toBe(500000)
})

it('restores the initial candle range before rebuilding a chart for display changes', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const initialRange = { from: 1785542400, to: 1785546000 }
  chartMocks.visibleRange = initialRange
  render(<App />)
  await screen.findByLabelText('BTC/USDT:USDT strategy chart')
  expect(chartMocks.setVisibleLogicalRange).toHaveBeenCalledExactlyOnceWith({ from: 0, to: 1.08 })

  fireEvent.click(screen.getByRole('button', { name: 'Toggle indicator ema' }))

  expect(chartMocks.setVisibleLogicalRange).toHaveBeenCalledTimes(1)
  expect(chartMocks.setVisibleRange).toHaveBeenCalledWith(initialRange)
})

it('links the crosshair timestamp across comparison charts without echo loops', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })
  await waitFor(() => expect(chartMocks.crosshairHandlers).toHaveLength(2))
  chartMocks.setCrosshairPosition.mockImplementationOnce(() => {
    chartMocks.crosshairHandlers[1]?.({ time: 1785546000 })
  })

  act(() => chartMocks.crosshairHandlers[0]({ time: 1785542400 }))

  expect(chartMocks.setCrosshairPosition).toHaveBeenCalledWith(101, 1785542400, expect.anything())
  expect(chartMocks.setCrosshairPosition).toHaveBeenCalledTimes(1)

  act(() => chartMocks.crosshairHandlers[0]({}))
  expect(chartMocks.clearCrosshairPosition).toHaveBeenCalledTimes(1)
})

it('loads candle pages needed by a restored or follower visible range', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&from=1785000000&to=1785546000')
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'candles') {
      const body = url.searchParams.has('before')
        ? { ...responses.candles, data: [], has_more: false, next_before: null }
        : { ...responses.candles, has_more: true, next_before: '2026-08-01T00:00:00Z' }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })

  await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => new URL(String(input)).searchParams.has('before'))).toBe(true))
})

it('lays out comparison charts as peers and shares indicator visibility within a strategy', async () => {
  const sameStrategyManifest = {
    ...responses.manifest,
    strategies: ['alpha'],
    pair_strategies: [
      { pair: 'BTC/USDT:USDT', strategy: 'alpha' },
      { pair: 'ETH/USDT:USDT', strategy: 'alpha' },
    ],
  }
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    return Promise.resolve({ ok: true, json: () => Promise.resolve(name === 'manifest' ? sameStrategyManifest : responses[name]) })
  }))
  const { container } = render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · alpha/ })

  const strategyGrid = container.querySelector('.strategy-grid.comparison')
  expect(strategyGrid).toBeInTheDocument()
  expect(strategyGrid).toHaveClass('columns-2')
  const fourColumns = screen.getByRole('button', { name: '4 columns' })
  expect(fourColumns).toHaveAttribute('aria-pressed', 'false')
  fireEvent.click(fourColumns)
  expect(fourColumns).toHaveAttribute('aria-pressed', 'true')
  expect(strategyGrid).toHaveClass('columns-4')

  const btcHeading = screen.getByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })
  const btcPanel = btcHeading.closest('.strategy-panel')
  const ethHeading = screen.getByRole('heading', { name: /ETH\/USDT:USDT · alpha/ })
  const ethPanel = ethHeading.closest('.strategy-panel')
  const widthHandle = screen.getByRole('separator', { name: 'Resize BTC/USDT:USDT · alpha chart width' })
  expect(widthHandle).toHaveAttribute('aria-valuenow', '1')
  fireEvent.keyDown(widthHandle, { key: 'ArrowRight' })
  fireEvent.keyDown(widthHandle, { key: 'ArrowRight' })
  expect(widthHandle).toHaveAttribute('aria-valuenow', '3')
  expect(btcPanel).toHaveStyle({ gridColumn: 'span 3' })

  fireEvent.click(screen.getByRole('button', { name: 'Focus BTC/USDT:USDT · alpha chart' }))
  expect(strategyGrid).toHaveClass('focus-layout')
  expect(btcPanel).toHaveClass('focused')
  expect(ethPanel).not.toHaveClass('focused')

  fireEvent.pointerDown(screen.getByRole('button', { name: 'Move ETH/USDT:USDT · alpha chart' }))
  expect(ethPanel).toHaveClass('dragging')
  fireEvent.pointerEnter(btcPanel!)
  expect(btcPanel).toHaveClass('drop-target')
  fireEvent.pointerUp(btcPanel!)
  const reorderedHeadings = [...strategyGrid!.querySelectorAll('.strategy-panel h2')].map((heading) => heading.textContent)
  expect(reorderedHeadings[0]).toContain('ETH/USDT:USDT')
  fireEvent.keyDown(screen.getByRole('button', { name: 'Move ETH/USDT:USDT · alpha chart' }), { key: 'ArrowRight' })
  const keyboardReorderedHeadings = [...strategyGrid!.querySelectorAll('.strategy-panel h2')].map((heading) => heading.textContent)
  expect(keyboardReorderedHeadings[0]).toContain('BTC/USDT:USDT')
  const toggles = await screen.findAllByRole('button', { name: 'Toggle indicator ema' })
  expect(toggles).toHaveLength(2)
  expect(toggles.every((toggle) => toggle.getAttribute('aria-pressed') === 'true')).toBe(true)
  expect(toggles[0].querySelector('span')).toHaveStyle({ backgroundColor: '#123456' })

  fireEvent.click(toggles[0])

  expect(screen.getAllByRole('button', { name: 'Toggle indicator ema' }).every((toggle) => toggle.getAttribute('aria-pressed') === 'false')).toBe(true)
  await waitFor(() => {
    const calls = chartMocks.addSeries.mock.calls as unknown as Array<[string, { title?: string } | undefined]>
    const emaSeries = calls.filter(([series, options]) => series === 'LineSeries' && options?.title === 'ema')
    expect(emaSeries).toHaveLength(2)
  })
})

it('keeps an identically named indicator independent between strategies', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /ETH\/USDT:USDT · beta/ })
  const toggles = await screen.findAllByRole('button', { name: 'Toggle indicator ema' })

  fireEvent.click(toggles[0])

  expect(toggles[0]).toHaveAttribute('aria-pressed', 'false')
  expect(toggles[1]).toHaveAttribute('aria-pressed', 'true')
})

it('loads earlier candle pages when a chart reaches its stored left boundary', async () => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'candles') {
      const next = url.searchParams.has('before')
        ? { ...responses.candles, data: [{ timestamp: '2026-07-31T23:00:00Z', open: 99, high: 101, low: 98, close: 100 }], has_more: false, next_before: null }
        : { ...responses.candles, has_more: true, next_before: '2026-08-01T00:00:00Z' }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(next) })
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  })
  vi.stubGlobal('fetch', fetchMock)
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await waitFor(() => expect(chartMocks.rangeHandlers).toHaveLength(2))
  expect(screen.queryByRole('button', { name: 'Load earlier candles' })).not.toBeInTheDocument()

  fireEvent.pointerDown(screen.getAllByLabelText('BTC/USDT:USDT strategy chart')[0])
  act(() => chartMocks.rangeHandlers[0]({ from: 1785542400, to: 1785546000 }))

  await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => new URL(String(input)).searchParams.has('before'))).toBe(true))
})

it('bounds the retained candle window while loading earlier pages', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const pages = [
    ['2026-08-04T00:00:00Z', 100],
    ['2026-08-03T00:00:00Z', 90],
    ['2026-08-02T00:00:00Z', 80],
    ['2026-08-01T00:00:00Z', 70],
  ] as const
  const candleRequests: Array<string | null> = []
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    if (name !== 'candles') return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
    const before = url.searchParams.get('before')
    candleRequests.push(before)
    const pageIndex = before === null ? 0 : Math.max(1, pages.findIndex(([timestamp]) => timestamp === before) + 1)
    const page = pages[Math.min(pageIndex, pages.length - 1)]
    const body = {
      ...responses.candles,
      data: [{ timestamp: page[0], open: page[1], high: page[1] + 1, low: page[1] - 1, close: page[1] }],
      has_more: pageIndex < pages.length - 1,
      next_before: pageIndex < pages.length - 1 ? page[0] : null,
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  const candleData = () => [...chartMocks.setData.mock.calls]
    .reverse()
    .map(([points]) => points as Array<{ open?: number }>)
    .find((points) => points.some((point) => point.open !== undefined))

  render(<App />)
  await screen.findByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })
  await waitFor(() => expect(candleRequests).toHaveLength(1))
  await waitFor(() => expect(chartMocks.rangeHandlers).toHaveLength(1))
  const initialSeriesCount = chartMocks.addSeries.mock.calls.length
  for (let pageIndex = 1; pageIndex < pages.length; pageIndex += 1) {
    const boundary = Date.parse(pages[pageIndex - 1][0]) / 1000
    fireEvent.pointerDown(screen.getByLabelText('BTC/USDT:USDT strategy chart'))
    act(() => chartMocks.rangeHandlers[0]({ from: boundary, to: boundary + 3600 }))
    await waitFor(() => expect(candleRequests).toHaveLength(pageIndex + 1))
    await waitFor(() => expect(candleData()?.some((point) => point.open === pages[pageIndex][1])).toBe(true))
  }

  expect(chartMocks.remove).not.toHaveBeenCalled()
  expect(chartMocks.addSeries).toHaveBeenCalledTimes(initialSeriesCount)
  expect(candleRequests).toEqual([null, pages[0][0], pages[1][0], pages[2][0]])
  await waitFor(() => expect(candleData()?.filter((point) => point.open !== undefined).map((point) => point.open)).toEqual([70, 80]))

  const newestBoundary = Date.parse(pages[2][0]) / 1000
  const newerRange = { from: newestBoundary, to: newestBoundary + 7200 }
  fireEvent.pointerDown(screen.getByLabelText('BTC/USDT:USDT strategy chart'))
  act(() => chartMocks.rangeHandlers[0](newerRange))
  await waitFor(() => expect(candleRequests).toHaveLength(pages.length + 1))
  expect(candleRequests.at(-1)).toBe(pages[0][0])
  await waitFor(() => expect(candleData()?.filter((point) => point.open !== undefined).map((point) => point.open)).toEqual([80, 90]))

  act(() => { for (let index = 0; index < 10; index += 1) chartMocks.rangeHandlers[0](newerRange) })
  expect(candleRequests).toHaveLength(pages.length + 1)
  expect(chartMocks.setVisibleLogicalRange.mock.calls.filter(([range]) => range.from === 0 && range.to === 1.08)).toHaveLength(1)
})

it('does not request earlier candle pages while fitting the initial candle range', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const boundary = { from: 1785542400, to: 1785546000 }
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'candles'
      ? { ...responses.candles, has_more: true, next_before: '2026-08-01T00:00:00Z' }
      : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  })
  vi.stubGlobal('fetch', fetchMock)

  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  await screen.findByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })
  await waitFor(() => expect(chartMocks.rangeHandlers).toHaveLength(1))
  await act(async () => { chartMocks.rangeHandlers[0](boundary) })

  expect(fetchMock.mock.calls.some(([input]) => new URL(String(input)).searchParams.has('before'))).toBe(false)
})

function orderWindowData() {
  return [responses.candles.data[0], ...['2026-08-02T00:00:00Z', '2026-08-03T00:00:00Z'].map((timestamp) => ({ ...responses.candles.data[0], timestamp }))]
}
function serveRecordedOrderWindow() {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'candles' ? { ...responses.candles, data: orderWindowData() } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
}

it('shows complete order details from generate_chart markers and supports time fallback clicks', async () => {
  serveRecordedOrderWindow()
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })
  await waitFor(() => expect(chartMocks.clickHandlers.length).toBeGreaterThan(0))

  const orderMarkers = chartMocks.markerCalls.flat().filter((marker) => marker.id?.startsWith('order-'))
  expect(orderMarkers.map((marker) => marker.text)).toEqual(expect.arrayContaining([
    expect.stringContaining('L1'),
    expect.stringContaining('+'),
    expect.stringContaining('-'),
  ]))
  expect(chartMocks.addSeries).toHaveBeenCalledWith('HistogramSeries', expect.objectContaining({ priceFormat: { type: 'volume' } }), 0)
  expect(chartMocks.addSeries).toHaveBeenCalledWith('LineSeries', expect.objectContaining({ color: '#123456', lineWidth: 3, title: 'ema' }), 0)
  expect(screen.getAllByText('1 trade · 100.00% win · 25 PnL (2.50%)')).toHaveLength(2)

  act(() => chartMocks.clickHandlers[0]({ hoveredObjectId: 'order-0-1' }))

  const tradeDetail = await screen.findByRole('dialog', { name: 'Chart trade detail' })
  expect(tradeDetail).toHaveTextContent('1.80R')
  expect(tradeDetail).toHaveAttribute('aria-modal', 'false')
  expect(document.querySelector('.modal-backdrop')).not.toBeInTheDocument()
  expect(screen.getByLabelText('Chart trade detail')).toHaveTextContent('ADD')
  expect(screen.getByLabelText('Chart trade detail')).toHaveTextContent('Position 10.10%')
  expect(screen.getByLabelText('Chart trade detail')).toHaveTextContent('Commission 0.20')
  expect(tradeDetail).toHaveTextContent('Total cost1.50Commission 1.20 · Funding 0.30')
  expect(tradeDetail).toHaveTextContent('First entry fill 100.00')
  expect(tradeDetail).toHaveTextContent('Average exit fill 102.50')
  expect(tradeDetail).toHaveTextContent('Requested 100.95 · Filled 101.00')
  expect(tradeDetail).toHaveTextContent('Slippage 0.05 (included in fill)')
  expect(screen.getByLabelText('Chart trade detail')).toHaveTextContent('2026-08-02 01:00 UTC')
  expect(screen.getByLabelText('Chart trade detail')).not.toHaveTextContent('+00:00')

  act(() => chartMocks.clickHandlers[1]({ hoveredObjectId: 'order-0-1' }))
  expect(screen.getAllByRole('dialog', { name: 'Chart trade detail' })).toHaveLength(1)

  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  act(() => chartMocks.clickHandlers[0]({ time: 1785628800 }))
  expect(await screen.findByLabelText('Chart trade detail')).toHaveTextContent('OPEN')
})

it('keeps same-time chart markers attached to their own trades', async () => {
  const second = {
    ...responses.candles.trades[0],
    pnl: -9,
    pnl_pct: -0.9,
    r_multiple: -0.7,
    orders: [{ ...responses.candles.trades[0].orders[0], order_id: 'other-open' }],
  }
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'candles' ? { ...responses.candles, data: orderWindowData(), trades: [...responses.candles.trades, second] } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await waitFor(() => expect(chartMocks.clickHandlers.length).toBeGreaterThan(0))

  act(() => chartMocks.clickHandlers[0]({ hoveredObjectId: 'order-1-0' }))

  expect(await screen.findByRole('dialog', { name: 'Chart trade detail' })).toHaveTextContent('-0.70R')
})

it('separates unrecorded trade costs from recorded zeros and keeps small values visible', async () => {
  const trade = {
    ...responses.trades.data[0], entry_price: 0.123456, exit_price: 0.2,
    total_cost: 0.0042, commission: null, funding_fee: 0,
  }
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'trades' ? { ...responses.trades, data: [trade] } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(await screen.findByText('2026-08-02 00:00 UTC'))

  const detail = screen.getByLabelText('Trade detail')
  expect(detail).toHaveTextContent('Entry fill 0.123456 → Exit fill 0.200000')
  expect(detail).toHaveTextContent('Total cost 0.0042 · Commission Not recorded · Funding 0')
})

it('closes the trade inspector when its chart leaves the active filter scope', async () => {
  serveRecordedOrderWindow()
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await waitFor(() => expect(chartMocks.clickHandlers.length).toBeGreaterThanOrEqual(2))
  act(() => chartMocks.clickHandlers[0]({ hoveredObjectId: 'order-0-1' }))
  expect(await screen.findByRole('dialog', { name: 'Chart trade detail' })).toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: 'Toggle pair ETH/USDT:USDT' }))

  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Chart trade detail' })).not.toBeInTheDocument())
  fireEvent.click(screen.getByRole('button', { name: 'All pairs' }))
  expect(screen.queryByRole('dialog', { name: 'Chart trade detail' })).not.toBeInTheDocument()
})

it('keeps the trade inspector open when another chart leaves the active filter scope', async () => {
  serveRecordedOrderWindow()
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await waitFor(() => expect(chartMocks.clickHandlers.length).toBeGreaterThanOrEqual(2))
  act(() => chartMocks.clickHandlers[0]({ hoveredObjectId: 'order-0-1' }))
  expect(await screen.findByRole('dialog', { name: 'Chart trade detail' })).toHaveTextContent('BTC/USDT:USDT')

  fireEvent.click(screen.getByRole('button', { name: 'Toggle pair BTC/USDT:USDT' }))

  expect(screen.getByRole('dialog', { name: 'Chart trade detail' })).toHaveTextContent('BTC/USDT:USDT')
})

it('keeps the newest MDD option response when an older request finishes later', async () => {
  let resolveAuto: ((value: { ok: boolean; json: () => Promise<typeof responses.mdd> }) => void) | undefined
  let resolveDaily: ((value: { ok: boolean; json: () => Promise<typeof responses.mdd> }) => void) | undefined
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input))
      const name = url.pathname.split('/').at(-1) as keyof typeof responses
      if (name !== 'mdd') return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
      return new Promise((resolve) => {
        if (url.searchParams.get('resolution') === '1d') resolveDaily = resolve
        else resolveAuto = resolve
      })
    }),
  )
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  await waitFor(() => expect(resolveAuto).toBeTypeOf('function'))
  fireEvent.change(screen.getByRole('combobox', { name: 'Resolution' }), { target: { value: '1d' } })
  await waitFor(() => expect(resolveDaily).toBeTypeOf('function'))

  resolveDaily!({ ok: true, json: () => Promise.resolve({ ...responses.mdd, resolution: '1d' }) })
  expect(await screen.findByText(/1d · worst point preserved/)).toBeInTheDocument()
  await act(async () => {
    resolveAuto!({ ok: true, json: () => Promise.resolve({ ...responses.mdd, resolution: 'raw' }) })
    await Promise.resolve()
  })

  await waitFor(() => expect(screen.getByText(/1d · worst point preserved/)).toBeInTheDocument())
})

it('shows MDD episode duration and sorts periods by the selected column', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')

  expect(await screen.findByText('3.00 days')).toBeInTheDocument()
  const durationSort = screen.getByRole('button', { name: 'Sort by duration' })
  const mddRows = () => within(durationSort.closest('table')!).getAllByRole('row')
  fireEvent.click(durationSort)
  expect(mddRows()[1]).toHaveTextContent('2026-08-10')
  fireEvent.click(durationSort)
  expect(mddRows()[1]).toHaveTextContent('2026-08-01')

  fireEvent.click(screen.getByRole('button', { name: 'View MDD period 2026-08-01T00:00:00Z' }))
  expect(chartMocks.setVisibleRange).toHaveBeenCalledWith({ from: 1785542400, to: 1785801600 })
})

it('renders trade MDD asset changes as a step line', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input))
      const name = url.pathname.split('/').at(-1) as keyof typeof responses
      const body = name === 'mdd' && url.searchParams.get('mode') === 'trade'
        ? { ...responses.mdd, mode: 'trade' }
        : responses[name]
      return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
    }),
  )
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  await screen.findByText('Max drawdown')

  chartMocks.addSeries.mockClear()
  fireEvent.change(screen.getByRole('combobox', { name: 'MDD mode' }), { target: { value: 'trade' } })

  await waitFor(() => expect(chartMocks.addSeries).toHaveBeenCalledWith(
    'LineSeries',
    expect.objectContaining({ lineType: 1 }),
    0,
  ))
})

it('renders HWM, offers monthly and yearly MDD resolution, and focuses a selected period', async () => {
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  await screen.findByText('Max drawdown')

  expect(screen.getByRole('option', { name: '1 month' })).toBeInTheDocument()
  expect(screen.getByRole('option', { name: '1 year' })).toBeInTheDocument()
  await waitFor(() => expect(chartMocks.addSeries).toHaveBeenCalledWith('LineSeries', expect.objectContaining({ title: 'HWM' }), 0))
  const range = { from: 1785542400, to: 1785801600 }
  fireEvent.click(screen.getByRole('button', { name: 'View MDD period 2026-08-01T00:00:00Z' }))
  expect(chartMocks.setVisibleRange).toHaveBeenCalledWith(range)
})

it('retries a failed Strategy Chart candle request in place', async () => {
  let candleAttempts = 0
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    if (name === 'candles' && candleAttempts++ === 0) return Promise.reject(new Error('candle page failed'))
    return Promise.resolve({ ok: true, json: () => Promise.resolve(responses[name]) })
  }))
  render(<App />)
  await screen.findByText('bt_20260823T093000Z_deadbeef')
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))

  expect(await screen.findByText('candle page failed')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Retry chart' }))

  expect(await screen.findByRole('heading', { name: /BTC\/USDT:USDT · alpha/ })).toBeInTheDocument()
  await waitFor(() => expect(screen.getAllByText('1 trade · 100.00% win · 25 PnL (2.50%)')).not.toHaveLength(0))
})

it('opens the selected recorded trade in its corresponding price chart', async () => {
  render(<App />)
  const trades = await screen.findByRole('heading', { name: 'Trades (net PnL)' })
  const row = trades.closest('section')!.querySelector('tbody tr')!
  fireEvent.click(row)
  fireEvent.click(screen.getByRole('button', { name: 'View price chart' }))
  await waitFor(() => expect(screen.getByRole('tab', { name: 'Strategy Chart' })).toHaveAttribute('aria-selected', 'true'))
  const url = new URL(window.location.href)
  expect(url.searchParams.get('pairs')).toBe(responses.trades.data[0].pair)
  expect(url.searchParams.get('strategies')).toBe(responses.trades.data[0].strategy_id)
  expect(Number(url.searchParams.get('from'))).toBeLessThan(Number(url.searchParams.get('to')))
})

it('shows the reason when selected account equity is unavailable instead of a numeric replay', async () => {
  const unavailable = 'No recorded attribution equity path'
  vi.stubGlobal('fetch', vi.fn(async (input) => {
    const name = new URL(String(input)).pathname.split('/').at(-1)!
    const payload = name === 'summary' ? { ...responses.summary, roi: null,
      availability: { roi: { state: 'unavailable', value: null, reason: unavailable } } } : responses[name as keyof typeof responses]
    return { ok: true, json: async () => payload }
  }))
  render(<App />)
  await screen.findByRole('heading', { name: 'Performance summary' })
  fireEvent.click(screen.getByText('Unavailable metrics and reasons'))
  expect(screen.getByText(`roi: unavailable — ${unavailable}`)).toBeVisible()
})

it('requests the recorded trade window before rendering a restored chart range', async () => {
  const end = Date.parse('2026-08-03T12:00:00Z') / 1000
  window.history.replaceState(null, '', `/?tab=strategy&from=${end - 86400}&to=${end}`)
  render(<App />)
  await waitFor(() => {
    const queries = vi.mocked(fetch).mock.calls.map(([input]) => new URL(String(input)))
    expect(queries.some((url) => url.pathname.endsWith('/candles') && url.searchParams.get('before') === new Date(end * 1000).toISOString())).toBe(true)
  })
})

it('omits order markers outside the loaded canonical candle window', async () => {
  window.history.replaceState(null, '', '/?tab=strategy')
  render(<App />)
  await waitFor(() => expect(chartMocks.clickHandlers.length).toBeGreaterThan(0))
  expect(chartMocks.markerCalls.flat().filter((marker) => marker.id?.startsWith('order-'))).toEqual([])
})

it('loads the adjacent newer candle page from the current window instead of jumping to latest', async () => {
  window.history.replaceState(null, '', '/?tab=strategy')
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    return { ok: true, json: async () => name === 'candles' ? { ...responses.candles,
      has_newer: true, next_after: responses.candles.data[0].timestamp } : responses[name] }
  }))
  render(<App />)
  await waitFor(() => expect(chartMocks.rangeHandlers.length).toBeGreaterThan(0))
  act(() => chartMocks.rangeHandlers[0]({ from: 1785542400, to: 1785542400 + 3600 }))
  await waitFor(() => {
    const queries = vi.mocked(fetch).mock.calls.map(([input]) => new URL(String(input)))
    expect(queries.some((url) => url.pathname.endsWith('/candles') && url.searchParams.get('after') === responses.candles.data[0].timestamp)).toBe(true)
  })
})


it('limits overview episode markers and restores the full view after focusing', async () => {
  const periods = Array.from({ length: 40 }, (_, index) => ({
    ...responses.mdd.periods[0], drawdown_pct: -index - 1,
    start: `2026-08-${String(index % 20 + 1).padStart(2, '0')}T00:00:00Z`,
  }))
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'mdd' ? { ...responses.mdd, periods } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  await screen.findByRole('heading', { name: 'MDD Analysis' })
  await waitFor(() => expect(chartMocks.markerCalls.at(-1)).toHaveLength(9))
  fireEvent.click(screen.getAllByRole('button', { name: /View MDD period/ })[0])
  await waitFor(() => expect(chartMocks.markerCalls.at(-1)).toHaveLength(3))
  expect(chartMocks.setVisibleRange).toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Full range' }))
  await waitFor(() => expect(chartMocks.markerCalls.at(-1)).toHaveLength(9))
})

it('refits the full overview range even when no episode is selected', async () => {
  render(<App />)
  await screen.findByRole('heading', { name: 'MDD Analysis' })
  await waitFor(() => expect(chartMocks.fitContent).toHaveBeenCalled())
  chartMocks.fitContent.mockClear()
  chartMocks.visibleRange = { from: 1785600000, to: 1785800000 }
  fireEvent.click(screen.getByRole('button', { name: 'Full range' }))
  await waitFor(() => expect(chartMocks.fitContent).toHaveBeenCalled())
})

it('renders declared scatter indicators as points and keeps subplot placement', async () => {
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const name = new URL(String(input)).pathname.split('/').at(-1) as keyof typeof responses
    const body = name === 'candles' ? { ...responses.candles,
      charts: { main_plot: { ema: { type: 'scatter', color: '#123456' } }, sub_plots: { oscillator: { rsi: { type: 'line', color: '#654321' } } } },
      data: responses.candles.data.map((row) => ({ ...row, ema: 99, rsi: 50 })) } : responses[name]
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
  }))
  render(<App />)
  await screen.findByRole('heading', { name: 'MDD Analysis' })
  fireEvent.click(screen.getByRole('tab', { name: 'Strategy Chart' }))
  await screen.findAllByLabelText('BTC/USDT:USDT strategy chart')
  expect(chartMocks.addSeries).toHaveBeenCalledWith('LineSeries', expect.objectContaining({ title: 'ema', lineVisible: false, pointMarkersVisible: true }), 0)
  expect(chartMocks.addSeries).toHaveBeenCalledWith('LineSeries', expect.objectContaining({ title: 'rsi', lineVisible: true }), 1)
})


it('reuses date formatters during repeated chart tick formatting and preserves UTC/KST rollover', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const original = Intl.DateTimeFormat
  const constructors = vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(function (...args) {
    return new original(...args)
  })
  render(<App />)
  await screen.findByLabelText('BTC/USDT:USDT strategy chart')
  const timestamp = Date.parse('2026-08-01T18:00:00Z') / 1000
  let tick = chartMocks.chartOptions.at(-1)?.timeScale?.tickMarkFormatter
  expect(tick?.(timestamp, 3)).toBe('18:00')
  const before = constructors.mock.calls.length
  for (let index = 0; index < 500; index += 1) tick?.(timestamp + index, 3)
  expect(constructors.mock.calls.length).toBe(before)
  fireEvent.change(screen.getByLabelText('Display timezone'), { target: { value: 'Asia/Seoul' } })
  tick = chartMocks.chartOptions.at(-1)?.timeScale?.tickMarkFormatter
  expect(tick?.(timestamp, 3)).toBe('03:00')
  expect(tick?.(timestamp, 2)).toBe('08-02')
  constructors.mockRestore()
})


it('keeps paging when a continuous drag overshoots all loaded timestamp bars', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  const requests: URL[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input))
    const name = url.pathname.split('/').at(-1) as keyof typeof responses
    requests.push(url)
    return { ok: true, json: async () => name === 'candles' ? {
      ...responses.candles, has_more: true, next_before: responses.candles.data[0].timestamp,
    } : responses[name] }
  }))
  render(<App />)
  const chart = await screen.findByLabelText('BTC/USDT:USDT strategy chart')
  await waitFor(() => expect(chartMocks.logicalRangeHandlers).toHaveLength(1))
  fireEvent.pointerDown(chart)
  act(() => chartMocks.logicalRangeHandlers[0]({ from: -4000, to: -2500 }))
  await waitFor(() => expect(requests.some((url) => url.searchParams.has('before'))).toBe(true))
})


it('clears retained marker indexes before replacing candle data and restores current markers', async () => {
  window.history.replaceState(null, '', '/?tab=strategy&pairs=BTC%2FUSDT%3AUSDT&strategies=alpha')
  serveRecordedOrderWindow()
  render(<App />)
  await screen.findByLabelText('BTC/USDT:USDT strategy chart')
  await waitFor(() => expect(chartMocks.markerCalls.at(-1)?.length).toBeGreaterThan(0))
  chartMocks.setData.mockImplementationOnce(() => {
    expect(chartMocks.markerCalls.at(-1)).toEqual([])
  })
  fireEvent.click(screen.getByRole('button', { name: 'Toggle indicator ema' }))
  await waitFor(() => expect(chartMocks.markerCalls.at(-1)?.length).toBeGreaterThan(0))
})
