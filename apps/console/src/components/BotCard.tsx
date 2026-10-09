import type { BotStatusWithConnection } from '../store/botStore';
import { ArrowRight, Activity, Clock, Server, TrendingUp, TrendingDown } from 'lucide-react';
import clsx from 'clsx';

interface BotCardProps {
    bot: BotStatusWithConnection;
    onClick?: () => void;
}

export const BotCard = ({ bot, onClick }: BotCardProps) => {
    return (
        <div
            onClick={onClick}
            className={`bg-surface rounded-xl p-6 border border-border-subtle transition-all group relative shadow-card ${onClick ? 'hover:border-blue-500/40 cursor-pointer hover:shadow-card-hover hover:-translate-y-0.5 hover:shadow-glow' : 'opacity-80'}`}
        >
            <div className="absolute top-4 right-4 flex gap-2">
                {bot.order_mode === 'paper' && (
                    <div
                        className="px-2 py-1 rounded-lg text-xs font-medium border bg-amber-500/10 text-amber-400 border-amber-500/20"
                        title="Paper trading: orders fill in this run's own book and none reaches the venue"
                    >
                        Paper
                    </div>
                )}
                {bot.position_side && (
                    <div className={clsx(
                        "px-2 py-1 rounded-lg text-xs font-medium border flex items-center gap-1",
                        bot.position_side === 'LONG'
                            ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/20"
                            : "bg-red-500/10 text-red-400 border-red-500/20"
                    )}>
                        {bot.position_side === 'LONG'
                            ? <><TrendingUp className="w-3 h-3" /> L</>
                            : <><TrendingDown className="w-3 h-3" /> S</>
                        }
                    </div>
                )}
                <div className={clsx(
                    "px-3 py-1 rounded-lg text-xs font-medium border",
                    bot.is_running
                        ? "bg-green-500/10 text-green-400 border-green-500/20"
                        : "bg-red-500/10 text-red-400 border-red-500/20"
                )}>
                    {bot.is_running ? "Running" : "Stopped"}
                </div>
            </div>

            <div className="flex justify-between items-start mb-4">
                <div>
                    <div className="flex items-center gap-2 mb-1">
                        <Server className="w-3 h-3 text-gray-600" />
                        <span className="text-xs text-gray-600 font-mono">{bot.connectionName}</span>
                    </div>
                    <h3 className="text-xl font-bold text-white group-hover:text-blue-400 transition-colors">
                        {bot.pair}
                    </h3>
                    <p className="text-gray-300 text-sm">{bot.config_name}</p>
                    <p className="text-gray-500 text-xs">{bot.strategy_name}</p>
                </div>
            </div>

            <div className="space-y-2 text-sm text-gray-500">
                <div className="flex items-center gap-2">
                    <Clock className="w-4 h-4" />
                    <span>{bot.timeframe}</span>
                </div>
                {bot.current_price && (
                    <div className="flex items-center gap-2">
                        <Activity className="w-4 h-4" />
                        <span className="font-mono">${bot.current_price.toFixed(2)}</span>
                    </div>
                )}
            </div>

            <div className="mt-4 pt-4 border-t border-border-subtle flex justify-between items-center text-sm">
                <span className="text-gray-600">
                    Last: {bot.last_updated ? new Date(bot.last_updated).toLocaleTimeString() : 'Never'}
                </span>
                <ArrowRight className="w-4 h-4 text-gray-600 group-hover:text-blue-400 group-hover:translate-x-0.5 transition-all" />
            </div>
        </div>
    );
};
