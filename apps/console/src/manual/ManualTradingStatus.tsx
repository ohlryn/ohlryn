export function ManualTradingStatus({ unavailable }: { unavailable?: string | null }) {
    return (
        <div className="p-8 text-sm text-gray-500" role="status">
            {unavailable ? `Manual trading is unavailable until the bot reports its account: ${unavailable}` : 'Loading…'}
        </div>
    );
}
