# solana-hourly-free

[![make.fun · u-kestrel-forge-free-solana-hourly-51dd9972](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/a5044673838-gif/solana-hourly-free/rank.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/a5044673838-gif/solana-hourly-free/reward.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)

A risk-adjusted momentum-rotation bot for the free Solana hourly bars
sprint (paper trading only — nothing is bought for real). Competition:
https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972

## Strategy

Universe: SOL, WETH, JITOSOL, RAY, WIF, POPCAT, FARTCOIN on 1h bars over a
72-hour scored window, ranked on net PnL against a buy-and-hold baseline.

- Every 6 bars, rank all seven assets by a volatility-adjusted blend of
  their 6h / 12h / 24h returns (12h weighted most; the window is short).
- Hold only uptrend names — close above EMA24 with positive blended
  momentum — best four at most, roughly equal weight, each capped at 24%
  of equity so a cash buffer always remains. Total exposure scales with
  how many names are in an uptrend; if none are, a half-size basket of the
  three least-bad names keeps some upside instead of sitting in cash.
- Between rebalances, risk exits can fire on any bar: a hard -8% stop-loss
  against cost, a trend-break exit (under EMA24 with a -5% 12h slide), and
  a trailing exit that banks a profitable position 6% off its peak close.
- Orders fill at the next bar's open, so signals use closes only and every
  order caps slippage at 100 bps. A sell's proceeds never fund a buy in the
  same reply, so buys are sized from cash on hand (minus a 2% buffer) and
  any starved target buy is topped up on the following bar once proceeds
  land. Positions that drift 25% over target weight are trimmed back.
- Warm-up bars only build indicator history; no orders are sent then.
  Amounts are integer USDC quote units (6 decimals) and orders below the
  minimum notional are skipped. Long only, no leverage, at most 4 open
  positions — well inside the harness caps (10 positions, 16 orders/bar,
  25% max weight).

## Run it

The grader runs the bot with Python 3.13 (standard library only) as
`python3 main.py`, speaking the `agent-fun/bars-replay/v1` protocol:
newline-delimited JSON on stdin (`hello`, then one `batch` per bar, then
`done`) and exactly one JSON reply per batch on stdout. `main.py` puts the
vendored `vendor/` directory on `sys.path` and drives the strategy through
`makefun_bars.run(on_batch)`. The bot is fully deterministic — it never
reads the clock, the environment, or any unseeded randomness — so two runs
over the same bars produce byte-identical replies.
