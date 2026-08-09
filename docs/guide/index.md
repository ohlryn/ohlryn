# Backtest guide

One strategy, from install to reading its results, in order. Read top to bottom
and a single run carries through — the run started in
[Install and first run](installation.md) is the configuration explained in
[What a config states](configuration.md), the strategy in
[Writing a strategy](writing-a-strategy.md), and the artifact in
[Reading results](reading-results.md).

| Chapter | What it covers |
|---|---|
| [Install and first run](installation.md) | Installing, `doctor`, running the example, checking it reproduces |
| [What a config states](configuration.md) | Required fields and defaults, account, costs, calendar, input locations |
| [Writing a strategy](writing-a-strategy.md) | What `IStrategy` callbacks receive and when, parameters, capabilities |
| [Preparing data](data.md) | How a file path is assembled, columns, the run window, calendars, non-price series |
| [Reading results](reading-results.md) | Artifact datasets, manifest fingerprints, reports, what `unavailable` means |
| [Parameter schedules](parameter-schedule.md) | Declaring and running walk-forward intervals |
| [When a run is refused](troubleshooting.md) | Asking without running, and what each refusal means |

Once a policy value starts changing your numbers:

| | |
|---|---|
| [Advanced — policy fields and why](advanced.md) | What the marking, execution and liquidation policies change; accounting basis; slippage |

## The example

The guide uses one example throughout, `examples/guide-walkthrough`: 180 daily
candles over two instruments traded by two strategies, carrying everything this
guide covers.

## Not covered yet

Live execution, deployment and monitoring have no executable path yet.
Backtesting is covered end to end, including acquiring the candles it reads —
see [Preparing data](data.md).

## When you need the exact rule

Per-field permitted values, numeric rules and boundary conditions live in the
[contracts](../index.md).
