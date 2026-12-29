---
title: "Order permissions and safety controls"
section: "Live operations"
purpose: "Check permissions before enabling orders. Learn when entries stop and how to resume safely."
---

# Order permissions and safety controls

## Before enabling orders

!!! warning "Check the destination first"

    With a funded account, enabling orders can lead to real trades. To simulate fills,
    [set up a paper account](paper-trading.md) first. In both modes, the bot checks
    the order setting and every strategy's verification record before allowing orders.

**1. Enable orders in the bot configuration.**

```jsonc
{
  "runtime": {
    "orders": "enabled"
  }
}
```

The command line has no second switch to enable orders.

**2. Match each strategy to its verified run.**

```jsonc
{
  "strategies": [
    {"id": "momentum", "live": {"verified_run": "runs/run-1b982bb3"}}
  ]
}
```

That is a backtest run directory you already produced. Assembly reads its
manifest and compares the engine version string and strategy source digest.
When the manifest contains a resolved `spec` object, it also compares strategy
parameters, per-instrument parameters, the inline schedule, fixed historical
instruments, timeframe, informative series, history budgets, event timing and calendar.

A mismatch in those checked values refuses
startup. A selector-only strategy has no fixed list to compare; its selector's
membership policy (every field except `refresh_interval_seconds`, which decides
no historical member) is compared instead, so a fixed run cannot verify a
selector-only document, or the reverse.

The comparison does **not** cover every computed fingerprint component. Margin
and the live refresh interval and order-policy declarations are not compared to the saved run,
and the computed semantic aggregate is not checked against a saved aggregate.
A manifest without a resolved `spec` object is refused; back-test the bot
document again. Use a current backtest artifact and review those remaining
inputs explicitly; `live doctor`'s fingerprint calculation is not proof that
all components were compared.

Check every strategy. Full verification requires the run artifact, an engine build receipt and a verification receipt.

The sealed `candidate.json` and original run manifest bind the run to the target's engine,
strategy source, documents, dependency lock and installation/import receipt. They do not
attest a full backtest on the target dependencies, verify the operator's judgement or bind
the run to an account. A legacy `verified_run` without those receipts is an operator's
selection. Read both lists printed by `live doctor` to see what passed.

A deployed candidate [sealed without a backtest](deploying.md#seal-without-a-backtest)
has no run to compare. Each start compares the whole installed release with the sealed
candidate instead, and a difference keeps orders closed.

!!! warning "Rehearse on a testnet where the venue has one"

    `venue.testnet` is how a run says it wants the rehearsal endpoint:

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    Of the connectors this package ships, Binance USDⓈ-M publishes one and
    Bybit V5 does not, so a Bybit rehearsal needs a `connector` plugin of your
    own.

    `live doctor` states which of three things happened, on its own line:
    no testnet was asked for; one was asked for and the connector **confirms**
    it is on one; or one was asked for and the connector does not report which
    endpoint it uses. The third is not a rehearsal you may rely on — a
    connector that takes arbitrary keyword arguments can accept `testnet` and
    ignore it. A connector whose signature cannot take the argument at all, and
    one that takes it and then reports it is *not* on a testnet, are both
    refused outright.

Run `ohlryn live doctor --config bot.jsonc` first. It performs both gates and
reports what it proved without opening anything. `ohlryn live run` has no
second order-enabling flag: `runtime.orders` is the standing deployment intent,
and the verified-run comparison is the independent evidence that keeps it from
trading edited strategy semantics.

!!! danger "Beyond this point orders reach a real account"

    With both gates passed, `ohlryn live run` places and cancels orders on
    the account whose credentials the bot resolves. Before the first such run: check the
    account is the one you meant, check the instruments and sizes the config
    states, run `live doctor` and read every line of it, and
    start with a runtime directory that has no checkpoint from another
    strategy. Initialize that runtime's safety state explicitly as described
    below; `runtime.orders: "enabled"` does not do it for you.

## Runtime safety controls

A safety halt blocks new exposure. It cannot grant order permissions or change your strategy's sizing rules.
The engine classifies a reduction by its effect on the strategy position. The exchange's
`reduce-only` flag concerns the net account position. See [shared accounts](live-protection.md#reconcile-shared-positions-and-orders).

The latch is a row in the runtime's ledger, beside the operator inbox and the
orders it withholds. A valid state has a schema version, a monotonic revision,
`running` or `entry-halted`, and the current incident id, occurrence time,
trigger, source and public-safe reason. `entry-halted` survives restart and is
applied before the first strategy decision. Missing, unreadable or corrupt
state is effectively `entry-halted`; none is silently repaired to `running`.

What stays a file is `safety.lock`, and deliberately. An exposure admission is
held open across the venue submit it authorised, so that a halt cannot report
success while an already-admitted order is still in flight. A SQLite write
transaction held that long would block the same run from recording the fill it
is waiting for -- the latch would stall the trading it exists to stop. The lock
is zero bytes, never grows, and stays owner-only (`0600`).

A new directory therefore starts with the synthetic incident id
`uninitialized`. Inspect it, then deliberately create the first `running`
revision:

```bash
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id uninitialized
```

A bot deployed with `ohlryn deploy apply` needs neither: the apply that starts
it arms a runtime directory that has never been armed, and only that
([Deploying](deploying.md#build-and-deploy-a-candidate)).

Halt locally with a reason suitable for the public observation surface:

```bash
ohlryn live safety halt --config bot.jsonc --reason "account observation degraded"
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id <current-incident-id>
```

`re-arm` must name the exact incident currently printed by `status`. Every new
halt creates a new incident and revision, so a stale recovery command cannot
clear a newer incident. Corrupt and unreadable documents cannot be
re-armed or overwritten by this CLI. Preserve and diagnose the bad artifact,
then deliberately quarantine it; `status` will report `uninitialized` and the
explicit initialization command above becomes available again.

`entry-halted` blocks only `SubmitOrder` requests that increase strategy risk (`INCREASE`).

- Decisions, reconciliation, observation, `CancelOrder`, `DECREASE` and protective submissions continue.
- On halt and on each startup, cancel only outstanding Ohlryn-managed increases. External orders and positions stay untouched. Classification follows strategy risk. One-way decreases use ordinary signed orders. Only account protectors set `reduceOnly`.
- Halt and submission share a lock. If halt wins, submission cannot start. Otherwise halt waits for the venue response and cancellation follows on the next safety refresh. **An in-flight order can fill before cancellation.**

The running bot records its API address in `api.json`. `ohlryn live safety halt` and `re-arm` use operator credentials (default `WEB_USERNAME` and `WEB_PASSWORD`).

| Bot state | `halt` | `re-arm` |
| --- | --- | --- |
| Running | Halt through the API | Resume through the API |
| Running but authentication, connection or request fails | Report a direct ledger write. The bot applies it within 30 seconds. | Fail without writing the ledger. |
| Stopped | Write the ledger for next startup | Write the ledger for next startup |

Automatic trips exist only when their positive thresholds are stated:

```jsonc
{
  "runtime": {
    "safety": {
      "account_observation_failure_threshold": 3,
      "order_command_refusal_threshold": 2
    }
  }
}
```

An account-observation success resets only the account-observation streak. A
successfully routed order command resets only the command-refusal streak. A
threshold trip latches and never auto-rearms. Omitting a threshold disables
that trigger; Ohlryn supplies no hidden default.

External/unmanaged orders,
external/manual positions and ledger-versus-venue reconciliation mismatches are
advisory evidence only: they do not trip safety-control, stop decisions, block
trading or authorize mutation of shared-account state.

The read-only observation v1 snapshot exposes the public safety state,
artifact status, revision, incident and reason at
`/api/v1/snapshot`; each server URL identifies one bot runtime and safety
changes are part of the combined revision. The server has no halt
or re-arm route. Local CLI access to the config and runtime directory remains
the mutation authority.

This pre-release contract intentionally keeps `api_version: "v1"` while adding
the required top-level `safety` projection and safety component of `revision`.
Strict v1 consumers must update with this release; the validated example is the
compatibility fixture. Later incompatible shapes require a new API version.

## Troubleshooting

| What you see | What it means |
|---|---|
| `another process already owns this runtime directory` | Another process holds the runtime lock. Identify the owner and stop it normally before restarting with the same runtime directory and ledger. Do not bypass the lock with `--runtime-dir` for the same bot/account: that can create a second writer without the existing checkpoint. On POSIX, process exit releases the lock; a leftover lock file alone does not mean it is held |
| `these environment variables are unset or empty` | The deployment did not export what venue.credentials names. The message names the variable, never its value |
| `declares behaviour the live driver does not run` | Your strategy uses a callback this release cannot drive live. The message names each one and why |
| `bot config strategy id must be a non-empty string` | Each inline strategy needs a stable `id` and a `class_name` selected from the workspace |
| `unknown strategy ... field: config` | External strategy-config references are withdrawn; state the entry inline in `strategies[]` |
| `must be spelled 'module.path:attribute'` | A plugin reference is missing its attribute half |
| `was verified by Ohlryn <version> and this is Ohlryn <version>` | The named run came from a different engine. Verify with this engine, or run the engine it names |
| `orders a read-only run cannot manage` | The checkpoint has live orders and this run cannot cancel them. Their timeouts are not driven until a run with orders enabled takes the directory over |
| `state: entry-halted` | New exposure is blocked. Read the artifact status, reason and current incident id; fix the cause and re-arm that exact incident deliberately |
| `artifact: corrupt` or `unreadable` | Exposure remains fail-closed and the CLI will not repair the document to `running`. Preserve and diagnose it before deliberately quarantining it |
| `strategy <id> failed to decide (candle)` | Your strategy raised. Its decision for this candle was lost and is asked again inside the candle; the other strategies' decisions and orders in the same round went on, and the traceback is on the diagnostic stream |
| `internal sweep: ... was due and had no timer` | The run's thirty-second sweep found a moment it should have had a timer for and ran it. Nothing was lost, but it is a scheduling defect worth reporting with the log line |
| `<command> was refused` | The coordinator or the venue rejected an order command — an expired key, an IP ban, too little margin, a duplicate id. The run continues and **exits non-zero**, because a run whose every command was refused otherwise looks exactly like a quiet one |
| `publishes no testnet endpoint to ask for` | `venue.testnet` was asked of a connector whose signature cannot take it. Bring a connector that has a rehearsal endpoint — dropping the line instead points the run at the live endpoint |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | The connector took the argument and did not act on it. That is its defect to fix, not yours to work around |

Diagnostics go to stderr and results go to stdout, so a service can capture the
two separately.
