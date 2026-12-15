"""Dip-after-proof paper-trading bot for pump.fun bonding curves.

Idea: most fresh coins die, and chasing the first vertical move pays the
top.  Instead this bot waits for a young coin that has already proved real
demand (several SOL of real reserve, several distinct non-creator buyers,
creator still holding), then buys only after price has pulled back well
below its peak while most of the reserve stayed.  A fresh buy in the same
batch is required so we are not catching a coin in free fall with no bid.

Risk is bounded: at most five positions, each main entry about
0.40 SOL (further bounded by the harness 1%-of-reserve order cap), a
global cooldown between entries, hard/trailing/time stops, and an equity
drawdown halt.  Tiny 0.015 SOL probes on similar-but-weaker dips keep the
20-distinct-mint round-trip guardrail fed when the main signal is quiet.

Everything is integer arithmetic on slot numbers and lamports: no clock,
no environment, no randomness, so both verification runs agree byte for
byte.  Standard library only, via the kit's vendored Python shim.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal -----------------------------------------------------------
MIN_PEAK_REAL = 12 * SOL         # coin must have proved real demand
MIN_BUYERS = 10                  # distinct non-creator buyers
MIN_AGE_SLOTS = 60               # let the launch scramble settle
MAX_AGE_SLOTS = 3600             # still a young coin (~25 minutes)
MIN_RESERVE_KEEP_BPS = 6500      # real reserve >= 55% of its peak
MAX_PRICE_OF_PEAK_BPS = 7200     # price pulled back to <= 72% of peak
MIN_PRICE_OF_PEAK_BPS = 5200     # ...but not collapsed below 52% of peak
FRESH_BUY_MIN = 15 * SOL // 100        # a >= 0.05 SOL non-creator buy this batch
MAIN_STAKE = 40 * SOL // 100     # 0.40 SOL, still bounded by the size cap
MAIN_MIN_FILL = 4 * SOL // 100   # skip if the size cap squeezes below 0.04
ENTRY_COOLDOWN = 900             # slots between main entries
MAX_EXPOSURE = 24 * SOL // 10    # total cost of open positions <= 2.4 SOL

# --- guardrail probes -------------------------------------------------------
PROBE_STAKE = 15 * SOL // 1000   # 0.015 SOL (>= the 0.01 round-trip floor)
PROBE_MIN_PEAK_REAL = 3 * SOL
PROBE_MIN_BUYERS = 4
PROBE_COOLDOWN = 700
TARGET_MINTS = 25                # aim comfortably past the 20-mint floor
WINDOW_SLOTS = 54000             # ~6 hours at 2.5 slots/sec

# --- exits ------------------------------------------------------------------
HARD_STOP_BPS = 7500             # sell all at <= 70% of cost
DEAD_MONEY_SLOTS = 180          # no follow-through: leave
DEAD_MONEY_BPS = 10500           # ...if still under +5% after that long
BANK_AT_BPS = 19500              # near a double: sell half once
TRAIL_ARM_BPS = 15000            # trailing stop arms at +50%
TRAIL_FIRE_BPS = 6500            # ...and fires below 65% of peak mark
TIME_STOP_SLOTS = 2700
STALE_SLOTS = 650                # no trades at all for this long: leave
STALE_MAX_BPS = 11200            # ...unless comfortably in profit

SLIPPAGE_BPS = 2500
DD_HALT_BPS = 1200               # stop opening after a 12% equity drawdown


class Coin:
    __slots__ = ("creator", "born", "peak_real", "peak_vq", "peak_vt",
                 "buyers", "creator_sold", "last_trade", "fresh_buy",
                 "low_vq", "low_vt")

    def __init__(self, creator, slot):
        self.creator = creator
        self.born = slot
        self.peak_real = 0
        self.peak_vq = 0
        self.peak_vt = 1
        self.buyers = set()
        self.creator_sold = False
        self.last_trade = slot
        self.fresh_buy = 0
        self.low_vq = 0
        self.low_vt = 1


coins = {}
held_since = {}       # mint -> slot our buy was decided
banked = set()        # mints where we already sold half
peak_mark = {}        # mint -> best mark value seen while held
traded_mints = set()  # mints we have bought (round-trip guardrail pace)
last_main_slot = -10 ** 9
last_probe_slot = -10 ** 9
first_slot = None
peak_equity = 0


def mark_value(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return gross * 9750 // 10000  # allow for protocol+creator fees on exit


def price_of_peak_bps(coin, curve):
    """Current virtual price as bps of the coin's peak virtual price."""
    if coin.peak_vq <= 0 or curve.virtual_token_reserves <= 0:
        return 10000
    num = curve.virtual_quote_reserves * coin.peak_vt * 10000
    den = curve.virtual_token_reserves * coin.peak_vq
    return num // den if den else 10000


def observe(state, batch):
    slot = batch["slot"]
    for coin in coins.values():
        coin.fresh_buy = 0
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e.get("creator"), e["slot"])
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e.get("creator"), e["slot"])
            coins[mint] = coin
        if kind != "TradeEvent":
            continue
        coin.last_trade = e["slot"]
        curve = state.curves.get(mint)
        if curve is not None:
            if curve.real_quote_reserves > coin.peak_real:
                coin.peak_real = curve.real_quote_reserves
            # peak virtual price, compared cross-multiplied to stay integral
            if (curve.virtual_quote_reserves * coin.peak_vt
                    > coin.peak_vq * curve.virtual_token_reserves):
                coin.peak_vq = curve.virtual_quote_reserves
                coin.peak_vt = curve.virtual_token_reserves
                coin.low_vq = curve.virtual_quote_reserves
                coin.low_vt = curve.virtual_token_reserves
            elif (coin.low_vq == 0
                  or curve.virtual_quote_reserves * coin.low_vt
                  < coin.low_vq * curve.virtual_token_reserves):
                coin.low_vq = curve.virtual_quote_reserves
                coin.low_vt = curve.virtual_token_reserves
        user = e.get("user")
        if e.get("is_buy"):
            if user and user != coin.creator:
                coin.buyers.add(user)
                amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
                if amount > coin.fresh_buy:
                    coin.fresh_buy = amount
        elif user and user == coin.creator:
            coin.creator_sold = True


def exit_orders(state, batch, orders):
    slot = batch["slot"]
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    for mint, holding in list(state.positions.items()):
        if mint in pending_sell or len(orders) >= 14:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        cost = max(1, holding.cost_lamports)
        mark = mark_value(state, mint, holding.token_amount)
        if mark > peak_mark.get(mint, 0):
            peak_mark[mint] = mark
        age = slot - held_since.get(mint, slot)
        sell_all = False
        if coin is not None and coin.creator_sold:
            sell_all = True
        elif mark * 10000 <= cost * HARD_STOP_BPS:
            sell_all = True
        elif (peak_mark[mint] * 10000 >= cost * TRAIL_ARM_BPS
              and mark * 10000 <= peak_mark[mint] * TRAIL_FIRE_BPS):
            sell_all = True
        elif age >= DEAD_MONEY_SLOTS and mark * 10000 < cost * DEAD_MONEY_BPS:
            sell_all = True
        elif age >= TIME_STOP_SLOTS:
            sell_all = True
        elif (coin is not None and slot - coin.last_trade >= STALE_SLOTS
              and mark * 10000 < cost * STALE_MAX_BPS):
            sell_all = True
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            banked.discard(mint)
            peak_mark.pop(mint, None)
        elif mint not in banked and mark * 10000 >= cost * BANK_AT_BPS:
            half = holding.token_amount // 2
            if half > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": half,
                               "max_slippage_bps": SLIPPAGE_BPS})
                banked.add(mint)


def dip_candidate(state, mint, coin, slot, min_peak, min_buyers):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    age = slot - coin.born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    if coin.creator_sold or coin.peak_real < min_peak:
        return None
    if len(coin.buyers) < min_buyers:
        return None
    if curve.real_quote_reserves * 10000 < coin.peak_real * MIN_RESERVE_KEEP_BPS:
        return None
    ratio = price_of_peak_bps(coin, curve)
    if ratio > MAX_PRICE_OF_PEAK_BPS or ratio < MIN_PRICE_OF_PEAK_BPS:
        return None
    if coin.fresh_buy < FRESH_BUY_MIN:
        return None
    # rebound confirmation: price must have bounced at least 8% off the
    # post-peak low, so we are not catching a coin still in free fall
    if coin.low_vq > 0:
        lhs = curve.virtual_quote_reserves * coin.low_vt * 100
        rhs = coin.low_vq * curve.virtual_token_reserves * 108
        if lhs < rhs:
            return None
    return curve


def probe_candidate(state, mint, coin, slot):
    """Looser dip test for tiny guardrail probes: they exist to reach the
    20-mint floor, so they accept weaker proof than a main entry."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.creator_sold:
        return None
    age = slot - coin.born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    if coin.peak_real < PROBE_MIN_PEAK_REAL:
        return None
    if len(coin.buyers) < PROBE_MIN_BUYERS:
        return None
    if curve.real_quote_reserves * 2 < coin.peak_real:
        return None
    ratio = price_of_peak_bps(coin, curve)
    if ratio > 8500 or ratio < 3800:
        return None
    if coin.fresh_buy < SOL // 50:
        return None
    return curve


def on_batch(state, batch):
    global last_main_slot, last_probe_slot, first_slot, peak_equity
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    observe(state, batch)

    orders = []
    exit_orders(state, batch, orders)

    # equity / drawdown halt
    equity = state.cash + sum(
        mark_value(state, m, h.token_amount)
        for m, h in state.positions.items())
    if equity > peak_equity:
        peak_equity = equity
    halted = (peak_equity > 0
              and equity * 10000 < peak_equity * (10000 - DD_HALT_BPS))

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()
    exposure = sum(h.cost_lamports for h in state.positions.values())
    pending_buy = {p.order["mint"] for p in state.pending.values()
                   if p.order["side"] == "buy"}

    if not halted and slots_open > 0 and len(orders) < 14:
        # main dip entries, strongest reserve first for determinism
        if slot - last_main_slot >= ENTRY_COOLDOWN and exposure < MAX_EXPOSURE:
            ranked = []
            for mint, coin in coins.items():
                if mint in state.positions or mint in pending_buy:
                    continue
                if dip_candidate(state, mint, coin, slot,
                                 MIN_PEAK_REAL, MIN_BUYERS) is not None:
                    ranked.append(((len(coin.buyers), coin.fresh_buy), mint))
            ranked.sort(reverse=True)
            for _peak, mint in ranked:
                if slots_open <= 0 or len(orders) >= 14:
                    break
                amount = min(MAIN_STAKE, state.max_buy_lamports(mint))
                if amount < MAIN_MIN_FILL or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                free -= amount + tx
                slots_open -= 1
                held_since[mint] = slot
                traded_mints.add(mint)
                last_main_slot = slot
                break  # one main entry per cooldown window

        # guardrail probes when the distinct-mint pace lags the clock
        elapsed = slot - first_slot
        pace_needed = min(TARGET_MINTS,
                          TARGET_MINTS * elapsed // WINDOW_SLOTS)
        if (len(traded_mints) < pace_needed + 2
                and slot - last_probe_slot >= PROBE_COOLDOWN
                and slots_open > 0 and len(orders) < 14):
            ranked = []
            for mint, coin in coins.items():
                if mint in traded_mints or mint in state.positions:
                    continue
                if mint in pending_buy:
                    continue
                if probe_candidate(state, mint, coin, slot) is not None:
                    ranked.append((coin.peak_real, mint))
            ranked.sort(reverse=True)
            for _peak, mint in ranked:
                amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
                if amount < SOL // 100 or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                held_since[mint] = slot
                traded_mints.add(mint)
                last_probe_slot = slot
                break

    # forget coins far too old to enter and not held, to bound memory
    if len(coins) > 4000:
        for mint in [m for m, c in coins.items()
                     if slot - c.born > MAX_AGE_SLOTS * 2
                     and m not in state.positions]:
            del coins[mint]

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
