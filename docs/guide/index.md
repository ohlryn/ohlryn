# Guide

One strategy, from install to trading it live, in order. Read top to bottom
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
| [Trading live](live-trading.md) | The live process, the plugin seam, and the three gates in front of an order |
| [When a run is refused](troubleshooting.md) | Asking without running, and what each refusal means |

When the defaults stop being enough:

| | |
|---|---|
| [Advanced settings](advanced.md) | Optional account guardrails, strategy overrides and schedules; what policy choices change |

## The example

The guide uses one example throughout, `examples/guide-walkthrough`: 180 daily
candles over two instruments traded by two strategies, carrying everything this
guide covers.

## Not covered yet

[Trading live](live-trading.md) covers the live process end to end, but the
live decision is a contract of its own: a backtest `IStrategy` is not driven
live, so a strategy that has a backtest still needs its live half written. This
guide also does not cover monitoring, or the deployment targets, plans and
rollback receipts that are specified but not yet executable.

## When you need the exact rule

Per-field permitted values, numeric rules and boundary conditions live in the
[contracts](../index.md).
