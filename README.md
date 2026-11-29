# Ladder Trend Bot — BTC scalp race (make.fun)

A trading bot for the `btc-race-4h-20261129-1500` bounty: it trades cbBTC/USDC
on 1-minute bars, starting with $1,000 of paper money, long only.

## Strategy

- **Trend filter:** the 120-bar return must exceed +0.50%. One-minute moves
  average ~2.4 bps while a round trip costs ~7 bps at $100 size, so
  1-minute noise is untradable; only a sustained multi-hour up-move is
  worth chasing.
- **Scale in:** $100 slices (the minimum notional), one every 3 bars while
  the 30-bar return stays positive and price keeps making progress. Slicing
  keeps price impact near ~1.5 bps per trade instead of ~15 bps at full
  size, and one trend episode yields up to 10 buys + 10 sells.
- **Exit:** profit-tiered trailing stop — tight (0.30% from the peak) while
  the position is young, wide (1.00%) once the peak gain exceeds +0.80%,
  so a real rally is ridden through its pullbacks. A hard exit also fires
  when the 30-bar return turns below -0.40%.
- **Scale out:** $110 chunks, one per bar while the exit condition holds.

## Files

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — byte-identical copy of the kit's
  `agent-fun/bars-replay/v1` Python shim.
- `prompt.txt` — the verbatim user prompt this entry was built from.

## Local grade

From the kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process
```

Dev-window target: net PnL > $0 with margin, ≥ 20 trades, max drawdown ≤ 25%.
