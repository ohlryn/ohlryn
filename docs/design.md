---
title: How Ohlryn works
---

# How Ohlryn works

Ohlryn records the path from a strategy signal to an order and its fills. If live and simulated results differ, compare one trade at a time to locate the first difference.

## Multiple strategies share one account

Ohlryn processes orders in time order. Each order sees the funds available after earlier orders.

<figure class="funds"><figcaption>Shared cash 100</figcaption><div><b>First order 70</b><span>Left 30</span></div></figure>

**Example.** Two strategies share 100 in cash. If the first spends 70, the second has 30 left. Testing each strategy separately with 100 hides that constraint. This illustration excludes borrowing and costs.

[Combine configurations](guide/backtesting.md) · [Account settings](config-and-account.md)

## Events within a candle have an explicit order

When a candle reaches both a stop and a target, Ohlryn checks the stop first. It checks risk again after opening or increasing a position on the same candle.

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

**Why it matters.** Open, high, low and close prices cannot reveal which threshold came first. The policy tells you which assumption shaped the result. It cannot reconstruct the actual price path.

[Execution order and liquidation](execution-policy.md)

## One strategy runs in both environments

A Python strategy computes its entry and exit signals. Ohlryn supplies market data and handles orders and fills for each environment.

<div class="flow"><b>Signal</b><span>→</span><b>Order</b><span>→</span><b>Fill</b></div>

**What this removes.** Changing one comparison operator when rewriting a strategy for live use can change a signal. Reusing the code avoids that discrepancy. Data arrival times and fill prices can still differ.

[Write a strategy](guide/writing-a-strategy.md) · [Supported live behavior](guide/live-trading.md)

## Order tracking survives a restart

Ohlryn tracks order identity and cumulative fills, then checks the exchange record on recovery.

<div class="flow"><b>Reconnect</b><span>→</span><b>Match order ID</b><span>→</span><b>Check remaining</b></div>

**Example.** A connection drops immediately after submission. The missing reply tells you little about whether the exchange accepted the order. Checking the existing order first reduces the risk of resubmitting it or counting a fill twice.

[Order recovery](live-execution.md) · [Exchange support](live-exchange.md)

## Each trade retains its cost breakdown

Ohlryn stores trades, orders, equity, costs and liquidations separately. Reports can be recomputed from those records.

<figure class="loss"><figcaption>DEMO/USDT &nbsp; · &nbsp; USDT</figcaption><div><span>Before costs</span><i style="width:59.7%"></i><b>−7.11</b></div><div><span>After costs</span><i style="width:100%"></i><b>−11.91</b></div></figure>

**In the first example**, one synthetic trade shows −7.11 USDT before costs and −11.91 USDT after costs. The difference is about 4.80 USDT.

[Inspect that trade](guide/reading-results.md)
