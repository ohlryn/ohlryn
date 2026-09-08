import { ChevronRight } from 'lucide-react'
import type { StrategyObservation } from '../types/observation'

export const StrategyList = ({
  strategies,
  selectedId,
  onSelect,
}: {
  strategies: StrategyObservation[]
  selectedId: string
  onSelect: (strategyId: string) => void
}) => (
  <aside aria-label="Bots" className="flex w-80 shrink-0 flex-col border-r border-border-subtle bg-surface">
    <header className="border-b border-border-subtle p-4">
      <h2 className="text-lg font-bold tracking-tight text-white">Bots</h2>
      <p className="mt-1 text-xs text-gray-600">Read-only strategies</p>
    </header>
    <div className="flex-1 space-y-1 overflow-y-auto p-2">
      {strategies.map((strategy) => {
        const selected = strategy.strategy_id === selectedId
        return (
          <button
            key={strategy.strategy_id}
            onClick={() => onSelect(strategy.strategy_id)}
            aria-current={selected ? 'page' : undefined}
            className={`flex w-full items-center gap-2 rounded-lg border px-3 py-2.5 text-left text-sm transition ${
              selected
                ? 'border-blue-500/30 bg-blue-500/15 font-semibold text-blue-300'
                : 'border-transparent text-gray-400 hover:bg-surface-elevated hover:text-white'
            }`}
          >
            <span className="min-w-0 flex-1 truncate">{strategy.strategy_id}</span>
            <span className="text-[10px] text-gray-600">{strategy.positions.length} pos</span>
            <ChevronRight className="h-3.5 w-3.5 shrink-0" />
          </button>
        )
      })}
    </div>
  </aside>
)
