---
title: "Robustness checks"
section: "Analysis and validation"
purpose: "Resample completed runs to see how sensitive the outcome is."
---

# Generic validation tools

`ohlryn.validation` owns the post-run analysis mechanisms that ask how much of a
realized result survives resampling. It runs outside the execution path: it
reads a finished run and never influences one.

The package draws one line. **Randomizing, resampling, perturbing and testing
are mechanism and live here. Deciding what counts as too risky is policy and
stays with the caller.** Every threshold that a verdict would read — ruin level,
confidence level, iteration budget, noise size, block length, null rate — is a
required argument with no default, so no cutoff can be inherited by accident.
Retention gates, pass/flag verdicts and their calibration are not part of this
package.

## `ohlryn.validation.monte_carlo`

`run_monte_carlo(pnl_sequence, initial_capital, *, n_iterations, confidence,
ruin_threshold, cone_percentiles, seed=None) -> MonteCarloResult`

Two resamplings of one realized trade sequence answer two questions:

- **Shuffle** reorders the same trades. It isolates how much of the observed
  drawdown came from order luck, and supplies the drawdown interval, the ruin
  probability and the equity cone.
- **Bootstrap** draws trades with replacement. It varies the composition of the
  sequence, and supplies the return and profit-factor intervals.

Trade PnL is restated against the capital standing before each trade, so the
equity curve compounds and every figure is a percentage.

`ruin_threshold` is the fraction of initial capital, above 0 and at most 1,
below which a simulated path counts as ruined. Above 1 the line would sit over
the opening balance and every path would read as ruined, so it is rejected.
`confidence` is the two-sided interval width in percent.
`cone_percentiles` are the equity-cone levels to project, and they key the
returned mapping exactly as given.

Results are frozen and their arrays are read-only: a result records what a run
produced and is not a scratch pad.

## `ohlryn.validation.perturbation`

`perturb_ohlcv(frame, spec, generator) -> DataFrame` returns a jittered copy of
an OHLCV frame, leaving index, `date` and `volume` untouched. Each OHLC point is
displaced by `noise_frac` of the bar's ATR, with the displacements block
bootstrapped from the series' own standardized log returns so that short-range
autocorrelation survives. Noise is centered on the original path, so the
close-to-close trend is preserved: this tests fill and path sensitivity, not
regime dependence. OHLC bounds are re-established afterwards and every price is
floored above zero.

`require_valid_ohlc(frame)` raises `ValueError` unless every bar brackets its own
body and stays positive. `original_percentile(original, simulated)` reports where
a realized metric sits inside a simulated distribution; ties count as
not-exceeded, and an empty distribution returns NaN.

`PerturbationSpec` has no defaults. `noise_frac` scales the displacement against
the bar's ATR — 0 leaves the path untouched and 1 displaces by roughly one ATR.
Which level makes a result meaningful is an empirical question about a
particular set of strategies, and any cutoff read off the output is only valid
at the level it was calibrated against, so both the level and the cutoff belong
to the caller.

The noise scale is a private ATR that reports from the first bar.
`ohlryn.indicators.atr` is the canonical indicator and leaves its warm-up window
undefined, which is right for a strategy reading it as a signal and wrong here,
where every bar has to be perturbable. The two average the same true range and
agree exactly at the bar where Wilder's smoothing is seeded; past that the
indicator keeps smoothing and the scale does not.

## `ohlryn.validation.significance`

`binomial_test_p_value(successes, trials, null_rate) -> float` is the exact
two-sided binomial test: the probability of an outcome no more likely than the
one observed, under independent trials each succeeding at `null_rate`. It sums
every such outcome directly rather than approximating with a normal, which
drifts precisely where the question is usually asked — few trials, or a rate far
from even. Outcomes within a relative `1e-7` of the observed probability are
admitted, so the two halves of a symmetric tail are not split by a last-bit
difference. No trials returns `1.0`.

`null_rate` is required, like every other cutoff here: the rate being tested
against is the claim itself, and a default would let two runs be compared as
though they had asked the same question.

Two policy decisions stay outside this function, and both change the answer.
**What counts as a success** is the caller's — scoring a trade a win by the sign
of its result and scoring it by whether the account measurably moved are
different questions, and they produce different counts on the same run.
**Where to put the threshold** on the returned probability is the caller's too;
this returns a probability, never a verdict.

## Reproducibility

Given the same seed the numbers are exact.

- `run_monte_carlo` consumes one generator, shuffle first and bootstrap second.
  The stages are deliberately not domain-separated: splitting them would change
  every number a caller has already recorded.
- `perturb_ohlcv` draws for the `open`, `high`, `low` and `close` columns in that
  order.
- Omitting `seed` draws one from system entropy and records it as
  `MonteCarloResult.seed`, so an exploratory run stays replayable afterwards.
  `perturb_ohlcv` takes a generator instead, because a caller perturbing several
  instruments owns how it derives one stream per instrument.

## Migration parity

`tests/fixtures/validation-golden.json` captures the legacy backtester
implementation these tools replace, and `tests/test_validation_tools.py` asserts
digest equality for the resampled distributions, the perturbed candles and the
derived statistics.

One divergence is deliberate, classified `legacy-divergence`. A PnL sequence that
exhausts the account has no percentage return: the legacy implementation divides by the spent
balance, which turns a closing win into a loss and produces a drawdown beyond
-100%. `run_monte_carlo` refuses such a sequence instead. The refusal also keeps
every resampled path solvent, since no single trade can then lose more than the
capital standing before it.
