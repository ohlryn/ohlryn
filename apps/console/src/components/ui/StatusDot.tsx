export const StatusDot = ({ active }: { active: boolean }) => (
    <span className="relative flex h-2.5 w-2.5">
        {active && <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-30" />}
        <span className={`relative inline-flex rounded-full h-2.5 w-2.5 ${active ? 'bg-green-500' : 'bg-red-500'}`} />
    </span>
);
