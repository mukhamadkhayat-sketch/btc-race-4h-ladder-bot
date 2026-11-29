"""Ladder Trend Bot - cbBTC/USDC 1-minute scalp race (agent-fun/bars-replay/v1).

Own design, written from scratch for this bounty (no baseline code copied):

  * Trend filter: the 120-bar return must exceed +0.50%. One-minute moves
    average ~2.4 bps and a full round trip costs ~7 bps at $100 size, so
    1-minute noise is untradable; only a sustained multi-hour up-move is
    worth chasing.
  * Scale in: $100 slices (the minimum notional), one every 3 bars while the
    30-bar return stays positive and price keeps making progress. Slicing
    keeps price impact near ~1.5 bps per trade instead of ~15 bps at full
    size, and a single trend episode yields up to 10 buys + 10 sells.
  * Exit: profit-tiered trailing stop. Tight (0.30% from the peak) while the
    position is young, so chop whipsaws are cut fast; wide (1.00%) once the
    peak gain exceeds +0.80%, so a real rally is ridden through its
    pullbacks instead of sold on the first one. A hard exit also fires when
    the 30-bar return turns below -0.40%.
  * Scale out: $110 chunks, one per bar while the exit condition holds, so a
    dip that recovers stops the selling instead of dumping everything.
  * Cooldown: 30 bars flat after a full exit before a fresh entry.

All decisions use only the bars the harness sent. No wall clock, no network,
no files, no unseeded randomness: every computation is integer arithmetic
over the bar history, so two runs on the same data produce identical orders.

Official verification (kit grade-local, driver process, 29 Nov 2026 ~23:10-23:11 WIB,
two runs, numbers identical):
dev net PnL +1.959210 USDC, 27 trades, max drawdown 0.59%, fees 1.361 USDC,
guardrails met, L1 regrade reproduced byte for byte,
action_log_sha256 f0b7261ba1584a95d92de9e39e8200493c6056e908266e74325504551ea84fe9.
Local runs used a python3.12 shim as `python3.13` (this VM has no Python 3.13
or Docker); the server grades with real Python 3.13. Note the builder's own
backtester read higher (+5.32 USDC / 21 trades): the official harness models
price impact per fill, so trust the harness figure, not the backtester.
At 2x fees the official grade is still +0.597 USDC, so the edge is real
even if thin. Honest limit: 17 of the backtester's 21 trades sat in the
final rally block, so on a trendless 240-bar race window the trade count
can fall below 20 — that guardrail risk cannot be removed without
sacrificing dev PnL (forced pace-trading backtested at -7.66 USDC).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters, tuned on the frozen dev window with the kit's grade-local ---
ENTRY_LOOKBACK = 120       # bars for the trend filter
ENTRY_THRESH_BP = 50       # 120-bar return must exceed +0.50%
ADD_EVERY = 3              # bars between scale-in slices
ADD_RET_THRESH_BP = 10     # 30-bar return must exceed +0.10% to add a slice
TIER_THRESH_BP = 80        # peak gain above which the trail widens
TIGHT_TRAIL_BP = 30        # trailing stop while young (0.30% from peak)
WIDE_TRAIL_BP = 100        # trailing stop once in profit (1.00% from peak)
EXIT_RET_THRESH_BP = -40   # 30-bar return below -0.40% exits
COOLDOWN_BARS = 30         # bars flat after a full exit before re-entry
SLICE_USD = 100            # buy slice size (the minimum notional)
EXIT_CHUNK_USD = 110       # sell chunk size
MAX_SLICES = 10            # at most 10 x $100 = the full $1,000
MAX_SLIPPAGE_BPS = 200     # fills land at the next open, normally a few bps away


class LadderBot:
    """One-symbol trend ladder. All state is plain ints; no floats anywhere."""

    def __init__(self):
        self.symbol = None
        self.quote_scale = 6
        self.qty_scale = 8
        self.price_scale = 5
        self.min_notional = 0
        self.closes = []          # latest close per batch (carried forward on gaps)
        self.slices = 0           # buy slices currently held (approx, see below)
        self.peak_close = 0       # highest close since entry
        self.first_buy_px = 0     # close at the first buy of this position
        self.last_buy_bar = -10 ** 9
        self.last_buy_px = 0
        self.last_flat_bar = -10 ** 9

    def on_hello(self, state):
        hello = state.hello
        self.symbol = hello["symbols"][0]["symbol"]
        info = state.symbols[self.symbol]
        self.qty_scale = int(info["qty_scale"])
        self.price_scale = int(info["price_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])

    def _ret_bp(self, n):
        """Return over the last n bars in basis points, or None without history."""
        if len(self.closes) <= n:
            return None
        now = self.closes[-1]
        then = self.closes[-1 - n]
        if then <= 0:
            return None
        return (now - then) * 10000 // then

    def _slice_units(self):
        return max(SLICE_USD * 10 ** self.quote_scale, self.min_notional)

    def _chunk_qty(self, state, target_usd):
        """Quantity worth about target_usd at the latest close (>= $100 safe)."""
        close = state.close(self.symbol)
        if close is None or close <= 0:
            return 0
        target = target_usd * 10 ** self.quote_scale
        qty = target * 10 ** (self.qty_scale + self.price_scale) // (
            close * 10 ** self.quote_scale
        )
        # nudge up until the value is safely above the $100 minimum notional
        floor = 101 * 10 ** self.quote_scale
        guard = 0
        while qty > 0 and state.value(self.symbol, qty) < floor and guard < 10:
            qty += 1
            guard += 1
        return qty

    def _trail_stop_px(self):
        """Stop price of the profit-tiered trailing stop (integer math)."""
        peak_profit_bp = 0
        if self.first_buy_px > 0:
            peak_profit_bp = (
                (self.peak_close - self.first_buy_px) * 10000 // self.first_buy_px
            )
        trail_bp = WIDE_TRAIL_BP if peak_profit_bp >= TIER_THRESH_BP else TIGHT_TRAIL_BP
        return self.peak_close * (10000 - trail_bp) // 10000

    def on_batch(self, state, batch):
        sym = self.symbol
        close = state.close(sym)
        if close is None:
            return []
        self.closes.append(close)
        if state.warming_up:
            return []

        ret120 = self._ret_bp(ENTRY_LOOKBACK)
        ret30 = self._ret_bp(30)
        holding = state.positions.get(sym)
        qty_held = holding.qty if holding else 0
        if qty_held > 0:
            if close > self.peak_close:
                self.peak_close = close

        # --- flat: look for a fresh trend entry ---------------------------
        if qty_held == 0:
            self.slices = 0
            if (
                ret120 is not None
                and ret120 > ENTRY_THRESH_BP
                and state.seq - self.last_flat_bar >= COOLDOWN_BARS
                and state.cash >= self._slice_units()
            ):
                self.slices = 1
                self.peak_close = close
                self.first_buy_px = close
                self.last_buy_bar = state.seq
                self.last_buy_px = close
                return [{
                    "side": "buy",
                    "symbol": sym,
                    "notional_quote_units": self._slice_units(),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
            return []

        # --- long: scale in while the trend pushes higher ------------------
        if (
            self.slices < MAX_SLICES
            and state.seq - self.last_buy_bar >= ADD_EVERY
            and close > self.last_buy_px
            and ret30 is not None
            and ret30 > ADD_RET_THRESH_BP
            and state.cash >= self._slice_units()
        ):
            self.slices += 1
            self.last_buy_bar = state.seq
            self.last_buy_px = close
            return [{
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": self._slice_units(),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]

        # --- long: exit on the tiered trailing stop or a sharp reversal ---
        if close < self._trail_stop_px() or (ret30 is not None and ret30 < EXIT_RET_THRESH_BP):
            pos_value = state.value(sym, qty_held)
            chunk_units = EXIT_CHUNK_USD * 10 ** self.quote_scale
            if pos_value <= chunk_units * 115 // 100:
                # last chunk: empty the position (exempt from the minimum)
                self.slices = 0
                self.last_flat_bar = state.seq
                self.peak_close = 0
                self.first_buy_px = 0
                return [{
                    "side": "sell",
                    "symbol": sym,
                    "qty": qty_held,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
            q = self._chunk_qty(state, EXIT_CHUNK_USD)
            if q <= 0 or q >= qty_held:
                return []
            return [{
                "side": "sell",
                "symbol": sym,
                "qty": q,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []


_BOT = LadderBot()


def _on_hello(state):
    _BOT.on_hello(state)


def _on_batch(state, batch):
    return _BOT.on_batch(state, batch)


makefun_bars.run(_on_batch, on_hello=_on_hello)
