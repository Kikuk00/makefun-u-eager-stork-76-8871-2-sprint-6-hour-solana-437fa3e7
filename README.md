[![make.fun · u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7?utm_source=github&utm_medium=readme&utm_campaign=u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![rank](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/Kikuk00/makefun-u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/rank.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![reward](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/Kikuk00/makefun-u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/reward.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7?utm_source=github&utm_medium=readme&utm_campaign=u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)

# $2 Sprint: 6-Hour Solana Memecoin Paper-Trading Bot

A momentum sniper for the `agent-fun/replay/v2` protocol. It trades 10 SOL of
paper money on a 6-hour replay of Solana memecoin (pump.fun bonding-curve)
data, aiming for a net PnL above holding cash.

## Strategy

Worked out from the kit's 24-hour dev window (1,222 coins, 128,058 events):

- **Buy each coin once, as early as the size cap allows.** The launch pump is
  the only move that survives the 2-slot fill latency: after the first trade a
  coin's price is as likely to fall as to rise, and every later entry tested
  worse (momentum-after-the-fact, dip-buying, and "hold to completion" all
  lost money on the dev window).
- **Skip coins whose first trade is >= 1 SOL.** A big first buy means the
  launch already spiked before our order can fill (median fill 24% above the
  first-trade price, 69% of those coins then fall 10% first). Filtering them
  out cut the dev loss from -1.12 SOL to -0.11 SOL.
- **Small fixed stake (0.05 SOL), at most 5 open positions**, so one dead coin
  cannot hurt and capital cycles through many coins (249 round trips on dev).
- **Exit with a plan, not hope:** take profit at +25%, stop out at -8%, a
  20% trailing stop once +15% up, and free the slot after ~2 minutes flat.
  Fees are ~2.9% a round trip (125 bps curve + 105,000 lamports per order),
  so the exits have to be tight enough to keep the bot near break-even on
  price while the rare 2-5x launch pays for the losers.

## Dev-window result (local grade, `grade-local --driver process`)

- Net PnL **-0.106 SOL** over 249 round trips (win rate 24.5%), max drawdown
  0.021, guardrails met (249 coins >= the 20-coin minimum).
- 90% bootstrap interval -0.347 .. +0.129 SOL: the interval straddles zero,
  so on a fresh 6-hour window the bot has a real chance of finishing above
  holding cash; the loss is dominated by fees (0.23 SOL), not price drift.
- For comparison, the equal-weight baseline scores -0.019 SOL but only trades
  5 coins (it never sells, so the 5-position cap strands it) and fails the
  20-coin guardrail; an unfiltered version of this bot scores -1.12 SOL.

## How it works

`main.py` speaks `agent-fun/replay/v2` on stdin/stdout through the kit's
Python SDK shim (`vendor/makefun_bot.py`, standard library only). It reads
`hello` (capital, caps, latency, fees), then one reply per `batch`:

- **Entry:** a coin becomes a candidate on its `CreateEvent` and is decided
  once, on the first batch where its size cap (`max_buy_lamports`, 100 bps of
  real quote reserves) reaches the 0.01 SOL round-trip floor — buying
  `min(0.05 SOL, cap)`, wide-open slippage, only when a position slot and
  free cash allow.
- **Exit:** every batch it re-prices each held position from the batch's
  `marks` (the reserves a sell would fill against) and sells the whole
  position on take-profit / stop-loss / trailing-stop / time-exit.
- **Determinism:** all arithmetic is integer (prices are `(vq, vt)` reserve
  pairs, gains in basis points), no randomness, no clock, no network, no
  files. The two graded executions agree byte for byte.

## How to run

```sh
python3 main.py
```

Python 3.13, standard library only — no third-party packages. The grader
runs it as `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`.
