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
| [Trading live](live-trading.md) | The live process, the plugin seam, and the two gates in front of an order |
| [Deploying a bot](deploying.md) | The three documents a deployment is made of, running one here, then putting it on a server |
| [Observing a mainnet canary](mainnet-canary.md) | The read-only API, evidence checklist and production stop gates |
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

[Trading live](live-trading.md) drives the same `IStrategy` used by a backtest,
and [Observing a mainnet canary](mainnet-canary.md) exposes its read-only
runtime evidence. A read-only React client and monitor-token authentication are
implemented; see the [operator console runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md).
[Trading live](live-trading.md) also documents durable safety-control and optional
consecutive-failure triggers. Production hosting, deployment/rollback automation
and operational approval remain outside the guide.

## When you need the exact rule

Per-field permitted values, numeric rules and boundary conditions live in the
[contracts](../index.md).
