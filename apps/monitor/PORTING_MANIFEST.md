# Vector `web_ui` port manifest

Source: `/Users/dante/git/vector-backtester` at
`9baf4439dd27377b3b6d64d7d70954cedcdc0663`.

The source contains 71 TypeScript/TSX/CSS files. `src/assets/react.svg` is the
only additional asset and is dropped as unused Vite starter artwork.

Status vocabulary:

- `port now`: behavior and visual language move without a contract change.
- `adapt now`: the same user task moves onto the Ohlryn v1 observation DTO.
- `drop`: intentionally excluded from the read-only monitor.

| # | Vector source | Decision | Ohlryn target or follow-up requirement |
|---:|---|---|---|
| 1 | `src/App.css` | drop | Empty starter stylesheet. |
| 2 | `src/App.tsx` | adapt now | `src/App.tsx`; retain the shell and canonical `/`, `/bots/:connectionId`, `/bot/:connectionId/:pair` route shape. |
| 3 | `src/components/BotCard.tsx` | adapt now | `src/components/BotCard.tsx`; strategy summary from v1 strategies, process, and safety. |
| 4 | `src/components/ConnectionManager.tsx` | adapt now | `src/components/ConnectionManager.tsx`; bot display name/base URL plus session-only monitor token, with authenticated GET snapshot validation. Runtime identity comes from the endpoint snapshot. |
| 5 | `src/components/ExchangeLogo.tsx` | drop | Venue branding is not public metadata; do not infer it from instrument IDs. |
| 6 | `src/components/GridOrderTable.tsx` | adapt now | `src/components/ManagedOrderTable.tsx`; read-only managed orders, with every cancel action removed. |
| 7 | `src/components/ManualTradingPanel.tsx` | drop | Write control is forbidden; no manual entry/add/reduce surface. |
| 8 | `src/components/MddGauge.tsx` | drop | MDD/RiskManager meaning is not published; supported realized metrics remain. |
| 9 | `src/components/Navbar.tsx` | adapt now | `src/components/Navbar.tsx`; preserve shell and connection selector, remove unsupported route links. |
| 10 | `src/components/PositionAllocationChart.tsx` | drop | Shared-account allocation is not inferred from venue net positions. |
| 11 | `src/components/PositionDetailModal.test.tsx` | drop | Public position fields are covered by the read-only table. |
| 12 | `src/components/PositionDetailModal.tsx` | drop | Public position fields are covered by the read-only table. |
| 13 | `src/components/PositionTable.test.tsx` | adapt now | `src/components/PositionTable.test.tsx`; read-only position and empty-state behavior. |
| 14 | `src/components/PositionTable.tsx` | adapt now | `src/components/PositionTable.tsx`; remove close controls and private/custom fields. |
| 15 | `src/components/RiskBadge.test.tsx` | drop | Do not translate Ohlryn safety into Vector RiskManager semantics. |
| 16 | `src/components/RiskBadge.tsx` | drop | Ohlryn safety has its own public badge. |
| 17 | `src/components/RiskManagementSection.tsx` | drop | No public RiskManager contract exists. |
| 18 | `src/components/SortableBotItem.tsx` | adapt now | `src/components/StrategyList.tsx`; preserve the BotDetail left sidebar and strategy navigation without private bot preferences. |
| 19 | `src/components/TradeDetailModal.test.tsx` | adapt now | Covered by `TradeHistoryTable.test.tsx`, including unknown actual fee. |
| 20 | `src/components/TradeDetailModal.tsx` | adapt now | Trade rows expose the public v1 fields inline; no private modal payload. |
| 21 | `src/components/TradeHistoryTable.tsx` | adapt now | `src/components/TradeHistoryTable.tsx`; actual fee stays unknown when unrecorded. |
| 22 | `src/components/TradePopover.tsx` | drop | The supported chart does not infer trade-to-candle coordinates. |
| 23 | `src/components/TradingChart.test.tsx` | adapt now | Candle/current-price behavior is covered by the BotDetail tests and strict API parser tests. |
| 24 | `src/components/TradingChart.tsx` | adapt now | `src/components/TradingChart.tsx`; bounded runner-owned closed candles and current price only. |
| 25 | `src/components/UniverseView.tsx` | adapt now | `src/pages/Universe.tsx`; displays the public universe snapshot identity when supplied by a strategy. |
| 26 | `src/components/backtest/TradeComparisonChart.test.tsx` | drop | Backtest is explicitly excluded from this monitor. |
| 27 | `src/components/backtest/TradeComparisonChart.tsx` | drop | Backtest is explicitly excluded from this monitor. |
| 28 | `src/components/backtest/TradeComparisonTable.test.tsx` | drop | Backtest is explicitly excluded from this monitor. |
| 29 | `src/components/backtest/TradeComparisonTable.tsx` | drop | Backtest is explicitly excluded from this monitor. |
| 30 | `src/components/charts/ChartLegend.tsx` | drop | The supported chart has a local, minimal legend. |
| 31 | `src/hooks/useExchangeStream.test.ts` | adapt now | `src/state/observationState.test.ts`; snapshot/delta/gap/reconnect behavior replaces venue streams. |
| 32 | `src/hooks/useExchangeStream.ts` | adapt now | `src/services/observationSession.ts`; REST bootstrap plus v1 WebSocket convergence. |
| 33 | `src/hooks/usePolling.test.ts` | drop | Continuous polling is replaced by REST bootstrap and WebSocket updates. |
| 34 | `src/hooks/usePolling.ts` | drop | No polling-only domain path in v1 monitor state. |
| 35 | `src/index.css` | port now | `src/index.css`; retain Tailwind tokens, surfaces, shadows, and motion. |
| 36 | `src/main.tsx` | port now | `src/main.tsx`; unchanged React 19 entry shape. |
| 37 | `src/pages/Backtest.tsx` | drop | Backtest execution and results are explicitly excluded. |
| 38 | `src/pages/BotDetail.test.tsx` | adapt now | `src/pages/BotDetail.test.tsx`; canonical route, sidebar/tab workspace, safety/availability/orders/positions/trades/reconciliation. |
| 39 | `src/pages/BotDetail.tsx` | adapt now | `src/pages/BotDetail.tsx`; retain Vector's sidebar + tab workspace and add the supported read-only candle/current-price chart. |
| 40 | `src/pages/ConnectionDetail.tsx` | adapt now | `src/pages/ConnectionDetail.tsx`; connection/runtime overview and strategy cards. |
| 41 | `src/pages/Dashboard.tsx` | adapt now | `src/pages/Dashboard.tsx`; retain the compact vertical `Active Processes` list and prioritize safety/process/evidence inline. |
| 42 | `src/pages/Logs.tsx` | drop | The engine no longer parses its event log to serve diagnostics; the operator log view is served upstream from the same file by byte cursor. |
| 43 | `src/pages/Performance.test.tsx` | adapt now | `src/pages/Performance.test.tsx`; accounting availability, ROI, and grouping behavior. |
| 44 | `src/pages/Performance.tsx` | adapt now | `src/pages/Performance.tsx`; authoritative realized/cost metrics, account observation, and explicit unknown values. |
| 45 | `src/pages/Strategy.tsx` | adapt now | `src/pages/Strategy.tsx`; public runtime strategy ID, timeframe, weight, and instruments only. |
| 46 | `src/pages/Universe.tsx` | adapt now | `src/pages/Universe.tsx`; public snapshot identity only, without invented ranking data. |
| 47 | `src/services/api.ts` | adapt now | `src/services/observationApi.ts` + `authSession.ts`; Bearer-authenticated endpoint-local GET read models and versioned-auth snapshot WebSocket. |
| 48 | `src/store/backtestStore.ts` | drop | Backtest is explicitly excluded. |
| 49 | `src/store/botPreferencesStore.ts` | adapt now | Selected connection is retained; private bot ordering is not. |
| 50 | `src/store/botStore.ts` | adapt now | `src/store/observationStore.ts`; one state machine over the v1 snapshot. |
| 51 | `src/store/connectionStore.ts` | adapt now | `src/store/connectionStore.ts`; durable `{name, baseUrl}` only. Legacy `runtimeId` is dropped during hydration. Monitor token is separate `sessionStorage`; exchange credentials/account ID are absent. |
| 52 | `src/test/setup.ts` | port now | `src/test/setup.ts`; Testing Library DOM matchers. |
| 53 | `src/types/index.ts` | adapt now | `src/types/observation.ts`; mirrors `ohlryn.server.dto` v1 without private extensions. |
| 54 | `src/utils/chart.test.ts` | adapt now | Chart projection is covered at the component and strict API parser seams. |
| 55 | `src/utils/chart.ts` | adapt now | SVG projection is local to `TradingChart.tsx`; no Vector domain inference is copied. |
| 56 | `src/utils/cost.test.ts` | adapt now | Unknown actual fee formatting is covered by trade table tests. |
| 57 | `src/utils/cost.ts` | adapt now | `src/utils/format.ts`; format observation availability instead of deriving cost. |
| 58 | `src/utils/customData.test.ts` | drop | Private custom-data semantics are not part of v1. |
| 59 | `src/utils/customData.ts` | drop | Private custom-data semantics are not part of v1. |
| 60 | `src/utils/errors.test.ts` | adapt now | `src/services/observationApi.test.ts`; public transport/version errors only. |
| 61 | `src/utils/errors.ts` | adapt now | Typed read-only transport errors in `observationApi.ts`. |
| 62 | `src/utils/exchangeBrand.ts` | drop | Venue metadata remains private/unpublished. |
| 63 | `src/utils/liveKline.test.ts` | drop | The monitor publishes bounded closed candles, not a browser venue stream. |
| 64 | `src/utils/liveKline.ts` | drop | The monitor publishes bounded closed candles, not a browser venue stream. |
| 65 | `src/utils/periodReturns.test.ts` | adapt now | Period aggregation is server-owned and covered by `tests/test_live_performance.py`. |
| 66 | `src/utils/periodReturns.ts` | adapt now | Period aggregation is server-owned; the browser renders the published daily periods. |
| 67 | `src/utils/riskFormat.ts` | drop | RiskManager/reference semantics remain unpublished; safety is not reinterpreted. |
| 68 | `src/utils/streamStatus.test.ts` | drop | Venue stream health is not exposed by v1. |
| 69 | `src/utils/streamStatus.ts` | drop | Connection freshness is owned by observation transport state instead. |
| 70 | `src/utils/tradeComparison.test.ts` | drop | Backtest is explicitly excluded. |
| 71 | `src/utils/tradeComparison.ts` | drop | Backtest is explicitly excluded. |

## Explicit exclusions

Backtest, MDD/RiskManager reinterpretation, inferred allocation, venue branding,
private strategy config/source, raw venue logs, live browser venue streams, and
all control surfaces are dropped. Adding any of them requires a separately
authorized public contract, capability, authentication, and safety Work Brief.
