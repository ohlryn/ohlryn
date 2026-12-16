---
title: "Metric definitions"
section: "Analysis and validation"
purpose: "Check the formula Ohlryn uses for each metric."
---

# Report metric reference

This page explains the metrics as Ohlryn computes and renders them. It is not a
list of generic finance definitions: where Ohlryn makes a specific choice, that
choice is stated explicitly. The versioned arithmetic and availability rules
remain normative in the [run artifact reporting contract](run-artifact-reporting.md).

The examples below come from the committed `examples/guide-walkthrough` run at
`created_at=2026-07-01T00:00:00Z`:

```text
Time Range: 2026-01-01T00:00:00.000000Z ~ 2026-06-29T00:00:00.000000Z
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  Win Rate             80.0% │   Calmar               95.27
  Market In Time      77.65% │   Underwater             21d
                             │   Trades                   5
  Commission: -23.3 │ Funding: -121.1 │ Slippage: -7.2 │ P&L Impact: -151.7

Monthly Returns
----------------------------------------------------------------------------------------------------------------------------
      | Total  |   01   |   02   |   03   |   04   |   05   |   06   |   07   |   08   |   09   |   10   |   11   |   12   |
----------------------------------------------------------------------------------------------------------------------------
2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
----------------------------------------------------------------------------------------------------------------------------
```

## Reading the summary grid

The default `summary-grid` renderer builds the grid from `generic-summary`,
`trade-quality`, `growth-profile`, and `drawdown-profile`. Values are rounded
for the terminal; `ohlryn report` retains the canonical metric precision.

| Label | Canonical source | What it measures |
|---|---|---|
| Time Range | `period_start`, `period_end` | Timestamps of the first and last close-marked equity observations. |
| ROI | `roi` | Endpoint return: `(last MTM equity / first MTM equity - 1) × 100`. It includes open-position marks present in those endpoint equity values. |
| CAGR | `cagr` | The same endpoint growth annualized over the fractional observed calendar-day span, using 365.25 days per year. It is not an average of calendar-year returns. |
| Win Rate | `trade-quality.win_rate` | Share of trades with a strictly positive `net_pnl` among trades that carry a net result. A zero-P&L trade is not a win. |
| Market In Time | `market_in_time` | Share of the observed equity time span covered by at least one open trade. Trade intervals are clipped to that span and overlapping intervals count once. |
| MDD | `mtm_mdd` | Worst signed decline of close-marked equity from its running close-marked peak. It is zero or negative. |
| Trade MDD | `realized_mdd` | For a declared FX conversion, worst signed decline of account-currency `equity` from its running peak. Legacy single-currency runs use `realized_equity`—banked capital with open marks removed. This is not the worst individual trade loss. |
| Calmar | renderer-derived | `CAGR / abs(realized_mdd)`, computed from the canonical unrounded inputs and then rounded to two decimals. Ohlryn deliberately uses realized MDD here, **not the displayed MDD**. It is omitted when realized MDD is zero or unavailable. |
| Underwater | `max_underwater_days` | Longest elapsed time from a close-marked equity peak until recovery to that peak. If the run ends below the peak, the unrecovered tail counts. |
| Trades | `generic-summary.trade_count` | Number of trade records in the run, whether or not every record can be scored by another definition. |

Except for Win Rate, the summary suppresses a scalar zero instead of drawing a
cell. Use `--renderer plain` or `ohlryn report` when the distinction between a
present zero and an omitted summary cell matters.

## The three drawdown marks

These metrics use different equity paths, so they can legitimately disagree.

| Metric | Path being marked | Running peak | Where it appears |
|---|---|---|---|
| `mtm_mdd` | `equity`, the account at each close mark | Close-marked `equity` | `MDD` in the summary |
| `intrabar_mdd` | `min_equity`, the worst supplied mark inside each observation | Close-marked `equity` | Available through `drawdown-profile`; its annual counterpart is `L.MDD(%)` in the yearly table |
| `realized_mdd` | Account `equity` for FX runs; otherwise `realized_equity` with open marks removed | Same as peak basis | `Trade MDD` in the summary; its annual counterpart is `T.MDD(%)` |

`intrabar_mdd` answers how far the account was marked down inside an
observation—the kind of level a stop or margin check could see.
`realized_mdd` answers how far banked capital fell. Neither is a substitute for
close-marked `mtm_mdd`.

## Cost signs and P&L Impact

Cost records use the ledger convention: a positive amount is a charge and a
negative commission or funding amount is a rebate or credit. The summary
negates each nonzero component for display. Thus a `23.3` commission charge is
shown as `Commission: -23.3`, while a negative funding cost would appear as a
positive Funding impact.

`P&L Impact` is the negative sum of the raw commission, funding, and slippage
ledger amounts—the sum of their unrounded displayed impacts. Each component and
the total are rounded independently, so adding the visible one-decimal values
can differ from `P&L Impact` by one rounding unit. It is a reporting total, not
necessarily `gross_pnl - net_pnl` or the cost ledger's cash delta. Slippage is
already realized through the adverse execution price; its cost record reports
that impact and must not be debited a second time.

For the underlying accounting distinction, follow
[Accounting basis—gross and net](guide/advanced.md#accounting-basis--gross-and-net).

## Monthly values and Total

Each mark-to-mark step is assigned to the calendar month of the later equity
observation and compounded within that month. A calendar month with no
observation is represented as a flat `0%` in the metric series; a month outside
the observed range is blank in the grid.

`Total` is the corresponding `yearly_returns` value. It compounds the canonical
monthly values before terminal rounding rather than adding them:

```text
Total = ((1 + Jan/100) × ... × (1 + Dec/100) - 1) × 100
```

That is why the walkthrough's canonical six monthly values compound to
`13.84%`; their arithmetic sum is not the yearly return. Because each visible
month and `Total` are rounded separately, compounding the two-decimal cells can
differ slightly (`13.83%` for the displayed walkthrough cells).

## The 12 registered definitions

Definition IDs state the accounting basis where it matters. `trade-quality`
uses `net_pnl`; every `gross-` definition uses `gross_pnl`. This table is a
reader's map, while the reporting contract owns complete arithmetic and decline
reasons.

| Definition | Question it answers | Main metrics |
|---|---|---|
| `annual-drawdown-profile` | How deep was each calendar year's close-marked, intrabar, and realized decline? | `annual_mtm_drawdown`, `annual_intrabar_drawdown`, `annual_realized_drawdown` |
| `cost-breakdown` | Which cost-ledger components made up the reported cost? | `commission_cost_total`, `funding_cost_total`, `slippage_cost_total` |
| `drawdown-profile` | How bad was the whole run under intrabar and banked-capital marks, beyond close-marked MDD? | `intrabar_mdd`, `realized_mdd` |
| `generic-summary` | What period ran, what did endpoint MTM equity return, how far did it fall, and how many records were produced? | `period_start`, `period_end`, `roi`, `mtm_mdd`, `trade_count`, `cost_total`, `liquidation_count` |
| `gross-annual-attribution` | In which opening year and on which side were gross-scored trades taken and won? | `annual_stats`: trade counts and win rates overall, long, and short |
| `gross-attribution` | Which instruments and strategies produced the gross trade result? | `instrument_stats`, `strategy_stats`: counts, win rate, gross P&L, profit factor, and long/short splits |
| `gross-r-multiple` | What edge did each trade produce per unit of declared or reconstructed risk, and what does that imply per year? | per-trade R, mean, sample standard deviation, mean/deviation, trade frequency, annualized R |
| `gross-running-capital-quality` | How did gross trades perform relative to capital reconstructed by accumulating the final gross results of earlier-opening trades? | win/average returns, reward-to-risk, profit factor, longest non-winning streak |
| `gross-trade-quality` | How did gross trades perform relative to observed MTM equity at entry? | `entry_scored_trade_count`, `win_rate`, `avg_trade_return` |
| `growth-profile` | How did close-marked equity compound over the observation window and calendar periods? | `cagr`, `max_underwater_days`, `monthly_returns`, `yearly_returns` |
| `statistical-validation` | How stable is annualized growth across bootstrap resamples of gross running-capital trade returns? | `cagr_ci`: 95% lower/upper bounds and point estimate |
| `trade-quality` | What did trades achieve after costs, and how much of the observed period did they occupy? | counts, net win rate and P&L totals, profit factor, `trade_cost_total`, long/short counts, `market_in_time` |

## Output surfaces

The CLI exposes three registered `--renderer` choices:

- `backtest-report` is the default for a candle backtest. It draws the report a
  strategy is judged by, in this order: the summary and cost line, the statistical
  checks (`render_statistical_validation`), the year table
  (`render_yearly_report_table`), per-instrument and per-strategy tables from
  `gross-attribution` when there are two or more groups (instruments beyond 30 are
  counted instead of drawn), and the year-by-month grid. It differs from
  `summary-grid` on purpose: the summary adds `R Multiple`
  (`gross-r-multiple.annualized_r_multiple`), its Win Rate is the gross one
  (`gross-trade-quality.win_rate` — a trade wins by the sign of its result before
  costs), Commission is commission plus slippage from the cost records, and every
  value is the two-decimal stored figure, so Calmar is computed from the rounded
  CAGR and Trade MDD. Colors are drawn only at a terminal (`--plain` turns them off).
- `summary-grid` is the default for an allocation run. It draws the compact summary,
  cost line, and year-by-month grid, while bare `--report` opens the local browser viewer. Query named sets with
  `ohlryn report <artifact> --definition <name>`.
- `plain` prints every metric of each requested set and preserves unavailable
  states and reasons. Units are shown where the plain layout needs them; it
  intentionally omits self-evident scalar units and structured-value units.
  With no requested set, it prints the four sets used by the summary.

Two additional public Python helpers draw specialized legacy-compatible views;
they are not `--renderer` choices:

- `render_statistical_validation` draws a two-sided binomial Win Rate test
  against `H₀=50%`. A win is a positive gross trade return against entry-time
  equity after that return is rounded to the displayed two decimals; the
  denominator is the total number of trade records. It also
  draws the bootstrap `CAGR 95% CI` and—when the model supplies a benchmark—
  benchmark return plus `Alpha = ROI - benchmark return`. This CAGR interval
  comes from resampled gross running-capital trade returns, so its point
  estimate need not equal endpoint-equity `growth-profile.cagr`.
- `render_yearly_report_table` draws `Annual(%)` from `yearly_returns`;
  `MDD(%)`, `L.MDD(%)`, and `T.MDD(%)` from the three annual drawdown paths;
  and gross trade counts/win rates attributed to the trade's opening year.
  `Long(%)` and `Short(%)` are different: they sum reduce/close order returns in
  the order's calendar year. Each contribution is `price difference × order
  quantity × side / entry-time equity`, with the price difference taken between
  requested price and the trade's entry execution price.

Metric availability has three states and undefined ratios are not zero. See
the [reporting contract's metric values and definition sections](run-artifact-reporting.md#metric-values)
when consuming the JSON rather than reading the terminal.
