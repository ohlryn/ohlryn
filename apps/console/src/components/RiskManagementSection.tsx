import type { ReactNode } from 'react';
import { Shield } from 'lucide-react';
import { riskPctColorClass, formatRiskPct } from '../utils/customData';

interface RiskManagementSectionProps {
    /** 진입 시점 계정 실현 자본 대비 초기 손절 리스크 */
    riskPct?: number;
    /** 같은 리스크를 그때의 equity(실현 + 미실현) 대비로 본 값 */
    riskPctEquity?: number;
    riskScale?: number;
    children?: ReactNode;
}

export const RiskManagementSection = ({ riskPct, riskPctEquity, riskScale, children }: RiskManagementSectionProps) => {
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
                {riskPctEquity != null && (
                    <div className="bg-surface-elevated p-3.5 rounded-xl border border-border-subtle">
                        <label className="text-[10px] text-gray-500 block mb-1.5 uppercase tracking-wider font-medium">Equity Risk</label>
                        <span className={`font-mono text-sm ${riskPctColorClass(riskPctEquity)}`}>
                            {formatRiskPct(riskPctEquity)}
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
