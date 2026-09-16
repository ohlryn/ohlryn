interface ExchangeLogoProps {
    exchange: string;
    className?: string;
}

const BinanceLogo = ({ className }: { className?: string }) => (
    <svg className={className} viewBox="0 0 126 126" fill="#F0B90B" xmlns="http://www.w3.org/2000/svg">
        <path d="M38.17 53.83L63 29l24.83 24.83 14.44-14.44L63 0.22 23.73 39.39l14.44 14.44z" />
        <path d="M0.22 63l14.44-14.44L29.1 63l-14.44 14.44L0.22 63z" />
        <path d="M38.17 72.17L63 97l24.83-24.83 14.45 14.43L63 125.78 23.73 86.61l-.01-.01 14.45-14.43z" />
        <path d="M96.9 63.01l14.44-14.44L125.78 63l-14.44 14.44L96.9 63.01z" />
        <path d="M77.44 62.99L63 48.55 52.2 59.35l-1.24 1.24L48.56 63l14.43 14.44L77.44 63v-.01z" />
    </svg>
);

const BybitLogo = ({ className }: { className?: string }) => (
    <svg className={className} viewBox="0 0 200 60" xmlns="http://www.w3.org/2000/svg">
        {/* B */}
        <path fill="white" d="M10 8h18.5c8 0 13.5 4.5 13.5 11.5 0 4.5-2.5 8-6.5 9.5 5 1.5 8 5.5 8 10.5 0 8-6 12.5-14.5 12.5H10V8zm18 17c3.5 0 5.5-2 5.5-5s-2-5-5.5-5H19v10h9zm1 18c3.5 0 6-2 6-5.5S32.5 32 29 32H19v11h10z" />
        {/* Y */}
        <path fill="white" d="M48 8h9l8 18 8-18h9L69.5 30V52h-9V30Z" />
        {/* B */}
        <path fill="white" d="M84 8h18.5c8 0 13.5 4.5 13.5 11.5 0 4.5-2.5 8-6.5 9.5 5 1.5 8 5.5 8 10.5 0 8-6 12.5-14.5 12.5H84V8zm18 17c3.5 0 5.5-2 5.5-5s-2-5-5.5-5H93v10h9zm1 18c3.5 0 6-2 6-5.5s-2.5-5.5-6-5.5H93v11h10z" />
        {/* I — orange accent */}
        <path fill="#F7A707" d="M127 8h9v44h-9V8z" />
        {/* T */}
        <path fill="white" d="M141 8h38v9h-14.5v35h-9V17H141V8z" />
    </svg>
);

export const ExchangeLogo = ({ exchange, className = 'w-6 h-6' }: ExchangeLogoProps) => {
    const name = exchange.toLowerCase();

    if (name.includes('binance')) {
        return <BinanceLogo className={className} />;
    }
    if (name.includes('bybit')) {
        return <BybitLogo className={className} />;
    }

    // Fallback: text badge
    return (
        <span className={`inline-flex items-center justify-center text-xs font-bold uppercase ${className}`}>
            {exchange.slice(0, 3)}
        </span>
    );
};
