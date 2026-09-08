import { ArrowRight, BriefcaseBusiness, History } from 'lucide-react'
import type { StrategyObservation } from '../types/observation'

export const BotCard = ({
  strategy,
  onClick,
}: {
  strategy: StrategyObservation
  onClick: () => void
}) => (
  <button
    onClick={onClick}
    className="group w-full rounded-xl border border-border-subtle bg-surface p-5 text-left shadow-card transition hover:-translate-y-0.5 hover:border-blue-500/40 hover:shadow-card-hover"
  >
    <div className="flex items-start justify-between gap-3">
      <div>
        <p className="text-xs font-semibold uppercase tracking-wide text-gray-600">Strategy</p>
        <h3 className="mt-1 font-bold text-white group-hover:text-blue-300">{strategy.strategy_id}</h3>
      </div>
      <ArrowRight className="h-4 w-4 text-gray-600 transition group-hover:translate-x-0.5 group-hover:text-blue-300" />
    </div>
    <div className="mt-4 flex gap-4 border-t border-border-subtle pt-4 text-sm text-gray-500">
      <span className="flex items-center gap-1.5"><BriefcaseBusiness className="h-4 w-4" /> {strategy.positions.length} positions</span>
      <span className="flex items-center gap-1.5"><History className="h-4 w-4" /> {strategy.trades.length} trades</span>
    </div>
  </button>
)
