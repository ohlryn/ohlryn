import type { ReactNode } from 'react';
import { Shield } from 'lucide-react';
import { riskPctColorClass, formatRiskPct } from '../utils/customData';

interface RiskManagementSectionProps {
    riskPct?: number;
    riskScale?: number;
    children?: ReactNode;
}

export const RiskManagementSection = ({ riskPct, riskScale, children }: RiskManagementSectionProps) => {
    return (
        <div>
            <h3 className="text-sm font-semibold text-white mb-3 flex items-center gap-2 uppercase tracking-wider">
                <Shield className="w-4 h-4 text-blue-400" />
                Risk Management
            </h3>
            <div className="grid grid-cols-2 gap-3">
                {children}
                {riskPct != null && (
                    <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                        <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Initial Risk</label>
                        <span className={`font-mono text-sm ${riskPctColorClass(riskPct)}`}>
                            {formatRiskPct(riskPct)}
                        </span>
                    </div>
                )}
                {riskScale != null && riskScale < 1.0 && (
                    <div className="bg-yellow-500/5 p-3.5 rounded-xl border border-yellow-500/20">
                        <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Risk Scale</label>
                        <span className="font-mono text-yellow-400 text-sm">
                            {(riskScale * 100).toFixed(0)}% Defensive
                        </span>
                    </div>
                )}
            </div>
        </div>
    );
};
