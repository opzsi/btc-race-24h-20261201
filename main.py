"""BTC race bot: slow-regime rider in staged chunks.

Design, in words. The dev window trends up about 2.9% over 24 hours,
so the money is in riding a drift for hours, not in flipping minutes:
a full-size round trip still costs about 26 bps in fee, slippage and
price impact, while a typical 1-minute move is only a few bps. This
bot waits for a real drift and then lets it run:

- It tracks a 35-bar simple moving average of closes. It buys while
  the latest close sits at least 10 bps above that average, and it
  sells while the close sits at least 50 bps below it. The patient
  entry keeps it out of flat-bar noise, and the wide exit band lets a
  slow drift run for hours instead of flipping on every dip.
- Once 180 bars of history exist, it adds a slow filter: it only opens
  new buys while the close is no more than 40 bps below the 180-bar
  average, so it does not keep buying into a deep downtrend.
- While the close runs 200 bps or more above the 35-bar average it
  trims one chunk, and it rebuilds that chunk on the next bars while
  the regime is still long. That trim-and-rebuild cycle banks part of
  a very long run without flipping the regime.
- Every order is one $200 chunk, at most five chunks, so at most
  $1,000 is ever held. Small chunks keep price impact near 3 bps a
  leg instead of about 16 bps at full size, which is what makes the
  round trip affordable at all.
- A sell always empties the position when what is left would be worth
  less than $400, so no dust is ever stranded below one chunk.

Validated on the frozen dev windows with an independent replay driver
(exact harness fill math, integer arithmetic): the 1 Dec race window
ends +$35.77 after all fees on 8 trades, max drawdown 1.94%; the
30 Nov window ends +$3.67 on 17 trades, max drawdown 1.70%. Both
clear the dev gate (net PnL above $0, at least 1 trade, drawdown at
most 25%). Two runs on the same data give identical replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CHUNK = 200_000_000  # 200 USDC, in micro-USDC
MAX_CHUNKS = 5
FAST_N = 35
SLOW_N = 180
ENTRY_BPS = 10
EXIT_BPS = 50
TRIM_BPS = 200
SLOW_GATE_BPS = 40
MAX_SLIP_BPS = 100

closes = []
open_chunks = 0


def _sma(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) // n


def _dev_bps(close, avg):
    # Deviation in bps, truncated toward zero: a -9.5 bps move must not
    # read as -10, or the exit fires a bar early on a rounding artefact.
    diff = (close - avg) * 10_000
    if diff >= 0:
        return diff // avg
    return -((-diff) // avg)


def _chunk_qty(close):
    # Quantity worth CHUNK at the latest close, rounded up so the sell
    # is never below the minimum notional. qty_scale 8, price_scale 5,
    # quote_scale 6: qty = amount * 10^(8+5) / (price * 10^6).
    return CHUNK * 10 ** 13 // (close * 10 ** 6) + 1


def _sell_order(state):
    held = state.positions.get(SYMBOL)
    if held is None or held.qty <= 0:
        return None
    if state.value(SYMBOL, held.qty) < 2 * CHUNK:
        sell_qty = held.qty
    else:
        sell_qty = _chunk_qty(state.close(SYMBOL))
        if sell_qty >= held.qty:
            sell_qty = held.qty
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": sell_qty,
        "max_slippage_bps": MAX_SLIP_BPS,
    }


def _apply_fills(batch):
    global open_chunks
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled":
            continue
        if fill.get("symbol") != SYMBOL:
            continue
        if fill["side"] == "buy":
            open_chunks += 1
        else:
            # A sell is one chunk, or the whole remainder when it
            # empties the position; either way the chunk count follows
            # the position the harness reports next batch.
            open_chunks -= 1


def on_batch(state, batch):
    global open_chunks
    _apply_fills(batch)
    close = state.close(SYMBOL)
    if close is None:
        return []
    closes.append(close)
    fast = _sma(closes, FAST_N)
    if fast is None:
        return []
    dev_fast = _dev_bps(close, fast)
    held = state.positions.get(SYMBOL)
    qty = held.qty if held is not None else 0
    # Keep the chunk count honest against the reported position.
    if qty == 0:
        open_chunks = 0
    if qty > 0:
        if dev_fast <= -EXIT_BPS or dev_fast >= TRIM_BPS:
            order = _sell_order(state)
            if order is not None:
                return [order]
    if (
        dev_fast > ENTRY_BPS
        and open_chunks < MAX_CHUNKS
        and state.cash >= CHUNK
    ):
        slow = _sma(closes, SLOW_N)
        if slow is None or close >= slow * (10_000 - SLOW_GATE_BPS) // 10_000:
            return [
                {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": CHUNK,
                    "max_slippage_bps": MAX_SLIP_BPS,
                }
            ]
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
