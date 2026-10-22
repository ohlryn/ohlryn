import { useState } from 'react';
import type { ChartCapabilities, ChartIndicator, ChartSetting } from '../types';

const columnsFor = (entry: ChartIndicator | undefined, setting: ChartSetting) =>
    entry?.output_variants?.[String(setting.params.stoch_type)] ??
    entry?.outputs.map((output) => output.column) ??
    [];
const button =
    'px-2 py-1 rounded text-xs border border-gray-700 text-gray-300 hover:text-white hover:border-gray-500 disabled:opacity-40';
export function ChartTools({
    capabilities,
    timeframe,
    onTimeframe,
    settings,
    onSettings,
    unavailable,
    calculationError,
    historyEnabled=false,
    onHistory,
}: {
    capabilities: ChartCapabilities | null;
    timeframe: string;
    onTimeframe: (tf: string) => void;
    settings: ChartSetting[];
    onSettings: (settings: ChartSetting[]) => void;
    unavailable: boolean;
    calculationError?: string | null;
    historyEnabled?: boolean;
    onHistory?: () => void;
}) {
    const [open, setOpen] = useState(false);
    const [search, setSearch] = useState('');
    const [draft, setDraft] = useState<ChartSetting | null>(null);
    const [error, setError] = useState<string | null>(null);
    const defaults = ['15m', '1h', '4h', '1d'];
    const [favorites, setFavorites] = useState(defaults);
    const pick = (entry: ChartIndicator) => {
        setError(null);
        setDraft({
            id: entry.id,
            instance_id: crypto.randomUUID(),
            params: Object.fromEntries(
                entry.params.map((p) => [p.name, p.default]),
            ),
            pane: entry.default_pane,
            visible: true,
            hiddenColumns: [],
        });
    };
    const entry = capabilities?.indicators.find(
        (item) => item.id === draft?.id,
    );
    const apply = () => {
        if (!draft || !entry || !capabilities) return;
        for (const param of entry.params) {
            const value = draft.params[param.name];
            if (
                (param.type === 'integer' || param.type === 'number') &&
                (typeof value !== 'number' ||
                    !Number.isFinite(value) ||
                    (param.type === 'integer' && !Number.isInteger(value)) ||
                    value < (param.min ?? -Infinity) ||
                    value > (param.max ?? Infinity))
            ) {
                setError(`${param.name}: enter ${param.min}–${param.max}`);
                return;
            }
        }
        if (
            typeof draft.params.fast_length === 'number' &&
            typeof draft.params.slow_length === 'number' &&
            draft.params.fast_length >= draft.params.slow_length
        ) {
            setError('fast_length must be less than slow_length');
            return;
        }
        const next = [
            ...settings.filter(
                (item) => item.instance_id !== draft.instance_id,
            ),
            draft,
        ];
        const outputs = next.reduce(
            (sum, item) =>
                sum +
                columnsFor(
                    capabilities.indicators.find((i) => i.id === item.id),
                    item,
                ).length,
            0,
        );
        if (
            next.length > capabilities.limits.instances ||
            outputs > capabilities.limits.series
        ) {
            setError(
                `Limit: ${capabilities.limits.instances} indicators / ${capabilities.limits.series} outputs`,
            );
            return;
        }
        onSettings(next);
        setDraft(null);
        setError(null);
    };
    return (
        <div
            className="relative flex items-center gap-1 flex-wrap"
            aria-label="Chart tools"
        >
            <div className="flex items-center bg-gray-800 rounded-lg p-0.5 text-sm">
                {favorites.map((tf) => {
                    const option = capabilities?.timeframes.find(
                        (item) => item.id === tf,
                    );
                    return (
                        <button
                            key={tf}
                            type="button"
                            aria-pressed={timeframe === tf}
                            disabled={!!capabilities && !option?.supported}
                            title={option?.reason ?? undefined}
                            onClick={() => onTimeframe(tf)}
                            className={`px-2.5 py-0.5 rounded-md text-xs disabled:opacity-30 ${timeframe === tf ? 'bg-surface-overlay text-white' : 'text-gray-500 hover:text-gray-300'}`}
                        >
                            {tf}
                        </button>
                    );
                })}
            </div>
            <details className="relative">
                <summary
                    className={`${button} cursor-pointer list-none`}
                    aria-label="More timeframes"
                >
                    TF +
                </summary>
                <div className="absolute left-0 top-full mt-2 z-40 w-64 max-h-80 overflow-auto rounded-lg border border-gray-700 bg-[#151923] p-2 shadow-xl">
                    {capabilities ? (
                        capabilities.timeframes.map((tf) => (
                            <div
                                key={tf.id}
                                className="flex items-center gap-1"
                            >
                                <button
                                    type="button"
                                    disabled={!tf.supported}
                                    title={tf.reason ?? undefined}
                                    onClick={(event) => {
                                        onTimeframe(tf.id);
                                        event.currentTarget
                                            .closest('details')
                                            ?.removeAttribute('open');
                                    }}
                                    className={`${button} my-0.5 flex-1 text-left`}
                                >
                                    {tf.label}
                                    {!tf.supported && (
                                        <span className="block text-[10px] text-gray-500">
                                            {tf.reason}
                                        </span>
                                    )}
                                </button>
                                <button
                                    type="button"
                                    disabled={!tf.supported}
                                    aria-label={`${favorites.includes(tf.id) ? 'Unfavorite' : 'Favorite'} ${tf.id}`}
                                    aria-pressed={favorites.includes(tf.id)}
                                    className="px-2 text-xs text-gray-500 disabled:opacity-30"
                                    onClick={() =>
                                        setFavorites((values) =>
                                            values.includes(tf.id)
                                                ? values.filter(
                                                      (value) =>
                                                          value !== tf.id,
                                                  )
                                                : [...values, tf.id],
                                        )
                                    }
                                >
                                    {favorites.includes(tf.id) ? '★' : '☆'}
                                </button>
                            </div>
                        ))
                    ) : (
                        <p className="p-2 text-xs text-gray-500">
                            {unavailable
                                ? 'More timeframes unavailable on this server.'
                                : 'Loading supported timeframes…'}
                        </p>
                    )}
                </div>
            </details>
            <button
                type="button"
                className={button}
                disabled={!capabilities}
                title={
                    unavailable
                        ? 'Indicators unavailable on this server'
                        : undefined
                }
                onClick={() => setOpen((value) => !value)}
            >
                Indicators{settings.length ? ` (${settings.length})` : ''}
            </button>
            {onHistory && <button type="button" className={`${button} ${historyEnabled?'border-blue-500 text-blue-300':''}`} aria-pressed={historyEnabled} onClick={onHistory} title="Show recorded Manual executions in the visible candle window">Trade history</button>}
            {open && capabilities && (
                <div
                    role="dialog"
                    aria-label="Chart indicators"
                    className="absolute left-0 top-full mt-2 z-40 w-[560px] max-w-[80vw] max-h-[65vh] overflow-auto rounded-lg border border-gray-700 bg-[#151923] p-3 shadow-xl"
                >
                    <div className="flex justify-between items-center mb-3">
                        <strong className="text-sm">
                            Indicators{' '}
                            <span className="text-gray-500 font-normal">
                                {capabilities.indicators.length} available
                            </span>
                        </strong>
                        <button
                            type="button"
                            className={button}
                            onClick={() => setOpen(false)}
                        >
                            Close
                        </button>
                    </div>
                    <div className="flex gap-3">
                        <div className="w-2/5 shrink-0">
                            <input
                                aria-label="Search indicators"
                                placeholder="Search indicators"
                                value={search}
                                onChange={(event) =>
                                    setSearch(event.target.value)
                                }
                                className="w-full rounded border border-gray-700 bg-gray-900 px-2 py-1 text-xs mb-2"
                            />
                            <div className="h-56 overflow-auto">
                                {capabilities.indicators
                                    .filter((item) =>
                                        item.id.includes(
                                            search
                                                .toLowerCase()
                                                .replaceAll(' ', '_'),
                                        ),
                                    )
                                    .map((item) => (
                                        <button
                                            type="button"
                                            key={item.id}
                                            onClick={() => pick(item)}
                                            className={`block w-full text-left text-xs px-2 py-1 rounded hover:bg-gray-800 ${draft?.id === item.id ? 'text-blue-300 bg-blue-500/10' : 'text-gray-400'}`}
                                        >
                                            {item.id.replaceAll('_', ' ')}
                                        </button>
                                    ))}
                            </div>
                        </div>
                        <div className="flex-1 min-w-0">
                            {draft && entry ? (
                                <>
                                    <div className="text-sm font-medium mb-2">
                                        {entry.id.replaceAll('_', ' ')}
                                    </div>
                                    {entry.params.map((param) => (
                                        <label
                                            key={param.name}
                                            className="flex items-center justify-between gap-2 text-xs text-gray-400 mb-2"
                                        >
                                            <span>{param.name}</span>
                                            {param.type === 'boolean' ? (
                                                <input
                                                    type="checkbox"
                                                    aria-label={param.name}
                                                    checked={
                                                        draft.params[
                                                            param.name
                                                        ] === true
                                                    }
                                                    onChange={(event) =>
                                                        setDraft({
                                                            ...draft,
                                                            params: {
                                                                ...draft.params,
                                                                [param.name]:
                                                                    event.target
                                                                        .checked,
                                                            },
                                                        })
                                                    }
                                                />
                                            ) : param.type === 'enum' ? (
                                                <select
                                                    aria-label={param.name}
                                                    value={String(
                                                        draft.params[
                                                            param.name
                                                        ],
                                                    )}
                                                    onChange={(event) =>
                                                        setDraft({
                                                            ...draft,
                                                            params: {
                                                                ...draft.params,
                                                                [param.name]:
                                                                    event.target
                                                                        .value,
                                                            },
                                                        })
                                                    }
                                                    className="bg-gray-900 border border-gray-700 rounded p-1"
                                                >
                                                    {param.choices?.map(
                                                        (value) => (
                                                            <option key={value}>
                                                                {value}
                                                            </option>
                                                        ),
                                                    )}
                                                </select>
                                            ) : (
                                                <input
                                                    type="number"
                                                    aria-label={param.name}
                                                    min={param.min}
                                                    max={param.max}
                                                    step={
                                                        param.type === 'integer'
                                                            ? 1
                                                            : 'any'
                                                    }
                                                    value={
                                                        Number.isNaN(
                                                            draft.params[
                                                                param.name
                                                            ],
                                                        )
                                                            ? ''
                                                            : String(
                                                                  draft.params[
                                                                      param.name
                                                                  ],
                                                              )
                                                    }
                                                    onChange={(event) =>
                                                        setDraft({
                                                            ...draft,
                                                            params: {
                                                                ...draft.params,
                                                                [param.name]:
                                                                    event.target
                                                                        .value ===
                                                                    ''
                                                                        ? NaN
                                                                        : Number(
                                                                              event
                                                                                  .target
                                                                                  .value,
                                                                          ),
                                                            },
                                                        })
                                                    }
                                                    className="w-24 bg-gray-900 border border-gray-700 rounded px-2 py-1"
                                                />
                                            )}
                                        </label>
                                    ))}
                                    <label className="flex justify-between text-xs text-gray-400 mb-2">
                                        Pane
                                        <select
                                            aria-label="Indicator pane"
                                            value={draft.pane}
                                            onChange={(event) =>
                                                setDraft({
                                                    ...draft,
                                                    pane: event.target.value as
                                                        | 'main'
                                                        | 'separate',
                                                })
                                            }
                                            className="bg-gray-900 border border-gray-700 rounded p-1"
                                        >
                                            <option value="main">
                                                Price overlay
                                            </option>
                                            <option value="separate">
                                                Separate pane
                                            </option>
                                        </select>
                                    </label>
                                    {entry.constraints?.map((text) => (
                                        <p
                                            key={text}
                                            className="text-[10px] text-gray-500"
                                        >
                                            {text}
                                        </p>
                                    ))}
                                    <button
                                        type="button"
                                        className={`${button} mt-2 bg-blue-500/15`}
                                        onClick={apply}
                                    >
                                        Apply
                                    </button>
                                </>
                            ) : (
                                <p className="text-xs text-gray-500 pt-2">
                                    Choose an indicator, edit its parameters and
                                    Apply.
                                </p>
                            )}
                        </div>
                    </div>
                    {calculationError && (
                        <p role="alert" className="text-xs text-red-300 mt-2">
                            {calculationError}
                        </p>
                    )}
                    {error && (
                        <p role="alert" className="text-xs text-red-300 mt-2">
                            {error}
                        </p>
                    )}
                    <div className="mt-3 border-t border-gray-800 pt-2 space-y-2">
                        {settings.map((setting) => (
                            <div key={setting.instance_id} className="text-xs">
                                <div className="flex gap-2 items-center">
                                    <label className="flex items-center gap-1 text-gray-300">
                                        <input
                                            type="checkbox"
                                            checked={setting.visible}
                                            onChange={(event) =>
                                                onSettings(
                                                    settings.map((item) =>
                                                        item.instance_id ===
                                                        setting.instance_id
                                                            ? {
                                                                  ...item,
                                                                  visible:
                                                                      event
                                                                          .target
                                                                          .checked,
                                                              }
                                                            : item,
                                                    ),
                                                )
                                            }
                                        />
                                        {setting.id.replaceAll('_', ' ')}
                                    </label>
                                    <button
                                        className="text-gray-500 hover:text-white"
                                        onClick={() => {
                                            setDraft({
                                                ...setting,
                                                params: { ...setting.params },
                                            });
                                            setError(null);
                                        }}
                                    >
                                        Edit
                                    </button>
                                    <button
                                        className="text-gray-500 hover:text-red-300"
                                        onClick={() => {
                                            onSettings(
                                                settings.filter(
                                                    (item) =>
                                                        item.instance_id !==
                                                        setting.instance_id,
                                                ),
                                            );
                                            if (
                                                draft?.instance_id ===
                                                setting.instance_id
                                            )
                                                setDraft(null);
                                        }}
                                    >
                                        Remove
                                    </button>
                                </div>
                                <div className="flex gap-2 flex-wrap text-[10px] text-gray-500 mt-1">
                                    {columnsFor(
                                        capabilities.indicators.find(
                                            (item) => item.id === setting.id,
                                        ),
                                        setting,
                                    ).map((column) => (
                                        <label
                                            key={column}
                                            className="flex gap-1 items-center"
                                        >
                                            <input
                                                type="checkbox"
                                                checked={
                                                    !setting.hiddenColumns.includes(
                                                        column,
                                                    )
                                                }
                                                onChange={(event) =>
                                                    onSettings(
                                                        settings.map((item) =>
                                                            item.instance_id ===
                                                            setting.instance_id
                                                                ? {
                                                                      ...item,
                                                                      hiddenColumns:
                                                                          event
                                                                              .target
                                                                              .checked
                                                                              ? item.hiddenColumns.filter(
                                                                                    (
                                                                                        value,
                                                                                    ) =>
                                                                                        value !==
                                                                                        column,
                                                                                )
                                                                              : [
                                                                                    ...item.hiddenColumns,
                                                                                    column,
                                                                                ],
                                                                  }
                                                                : item,
                                                        ),
                                                    )
                                                }
                                            />
                                            {column}
                                        </label>
                                    ))}
                                </div>
                            </div>
                        ))}
                    </div>
                    <p className="text-[10px] text-gray-600 mt-3">
                        Values use the displayed window and up to 5,000
                        preceding candles. Recursive indicators can change when
                        the calculation origin changes.
                    </p>
                </div>
            )}
        </div>
    );
}
