---
title: "Order of fills within a candle"
section: "Engine behavior"
---

# Order of fills within a candle {#execution-policy-and-stage-order}

A candle spanning 94–106 reaches both stop 95 and target 105. OHLC cannot establish the
order. Ohlryn checks the stop first.

<figure class="candle"><figcaption>Two paths through the same candle · Illustration with a high of 106 and a low of 94</figcaption>
<svg role="img" aria-label="Target reached first / Stop reached first" viewBox="0 0 510 206">
<path d="M15 43H390M15 163H390" stroke="currentColor" stroke-opacity=".4" stroke-dasharray="4 4"/>
<text x="409" y="48">Target 105</text><text x="409" y="168">Stop 95</text>
<path d="M24 103L141 31L270 175L386 91" fill="none" stroke-width="3.5" stroke="#078266" stroke-linejoin="round"/>
<path d="M24 103L141 175L270 31L386 91" fill="none" stroke-width="3.5" stroke="#c46a3c" stroke-linejoin="round" stroke-dasharray="7 5"/>
<circle cx="24" cy="103" r="4" fill="currentColor"/><circle cx="386" cy="91" r="4" fill="currentColor"/>
<text x="12" y="76">Open 100</text><text x="400" y="98">Close 101</text>
</svg>
<div class="legend"><span>Target reached first</span><span>Stop reached first</span></div></figure>

<div class="flow"><b>1 · Liquidation</b><span>→</span><b>2 · Stop</b><span>→</span><b>3 · Target</b></div>

This diagram compares three priorities. The full sequence follows.

Every run must declare `execution_policy.event_order`; there is no implicit
default. The only public identifier is currently `candle_event_order_v1`, resolved
as an immutable `ExecutionPolicySpec`. Missing fields, extra fields, and unknown
policy identifiers fail before execution.

Primary orders use the strategy’s `execution_policy.orders`, then the bot default, then the existing `OrderSpec`. `timeout_seconds` must be positive.

| `order_type` | `time_in_force` |
| --- | --- |
| `MARKET` | Forbidden |
| `LIMIT` | Required and supported by the connector |

Backtests preserve both settings in the resolved spec and fingerprint without simulating queue time. Live orders use the effective time in force and cancel on timeout without market conversion or a new semantic attempt.

`ohlryn.backtest.resolve_execution_stage_order` exposes the deterministic stage
precedence for later engine use. Its complete order is:

1. `funding`
2. `liquidation`
3. `stop_loss`
4. `entry`
5. `position_adjustment`
6. `exit`
7. `grid`
8. `ranking_entry`
9. `take_profit`

The resolver accepts only a list or tuple of stage identifiers. It preserves
duplicates and Python's stable relative order for equal stages, while rejecting
unknown identifiers. Funding is the pre-resolution account accrual stage;
price-event resolution is risk-first from liquidation through take profit.

Because the risk stages precede entry and position adjustment, runtimes must
separately re-evaluate risk in the same candle after opening or increasing
exposure; moving one risk callback ahead of entry is not sufficient. The
resolver only orders stage declarations; callback execution, position
accounting, cost application, funding settlement, and liquidation application
remain outside the resolver. Mark and liquidation calculations are the separate
pure-kernel contract below.

### Why liquidation precedes the declared stop

Intuitively a long's stop-loss sits above its liquidation price, so on a real
path the stop would usually trigger first. `candle_event_order_v1` still
resolves liquidation before `stop_loss` as a deliberate, conservative modeling
choice for candle-resolution research:

- **The intra-candle path is unknown.** When one candle's low breaches both
  the stop and the liquidation price, assuming the stop filled first at its
  declared price picks the most optimistic reconstruction of the worst candle.
- **Stops have no fill guarantee; liquidation engines do not wait.** In a
  crash or wick candle a stop market order can fill far through its trigger
  or lose the race entirely, while an exchange liquidation engine acts
  unconditionally on the mark price.
- **Bias the error against the strategy.** Treating any candle that touched
  the liquidation price as liquidated understates rather than overstates
  performance, which is the correct default for research results that gate
  real deployment.

The historical simulator ran liquidation last in the candle for a different
reason: later stages such as grid fills add exposure mid-candle, and a single
end-of-candle check was the one place that saw all of it.

`candle_event_order_v1`
replaces that design with the re-application rule above — every fill that opens
or increases exposure (entry, position adjustment, and grid)
re-applies the same candle's liquidation decision immediately, so late-stage
exposure keeps exactly the coverage the end-of-candle check provided, while
carried exposure is judged before any exit can rescue it at a better price.

For the same reason a liquidation decision is never skipped because a safer
declared stop exists on the position; the historical simulator's stop-safer
skip was deliberately removed when this contract was adopted.

A path-aware
variant — fill the stop first whenever the candle opens above it, since a
monotonic path must cross the stop before reaching the liquidation price, and
keep liquidation-first only for gap-through opens — is a recognized sound
alternative. It is intentionally not part of `candle_event_order_v1`; if
adopted it will ship as a new versioned policy identifier rather than a
behavior change to this one.
