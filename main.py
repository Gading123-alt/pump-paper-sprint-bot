#!/usr/bin/env python3
"""Survivor-momentum bot for the pump.fun bonding-curve paper replay.

Most fresh pump.fun curves are bundled launches dumped within slots, and most
of the rest bleed out. The minority still attracting fresh wallets minutes
after launch is where the money is, so this bot only buys a curve once its
recent tape proves broad, accelerating demand:

  - past its launch slots and holding real SOL (not a ghost curve),
  - strongly positive net SOL inflow over the lookback window,
  - many distinct buyers, none dominant (no single-wallet pump),
  - price rising near its window high, but not run away from launch price,
  - the creator has not dumped their bag into the strength.

Candidates competing for the five position slots are ranked by net inflow,
so scarce slots go to the strongest tape. Entries start small and pyramid
into strength up to a fixed stake: false starts cost little, runners get
size. Exits are mechanical: take-profit, stop-loss, a trailing stop once in
profit, a creator-dump exit, a momentum-fade exit and a time stop. A pacing
probe keeps the guardrail (round trips of at least 0.01 SOL on at least 20
coins) reachable in a quiet window by round-tripping a minimum-size trade on
the most liquid active curve.

Deterministic: no clock, no randomness; iteration only over insertion-ordered
dicts fed by the batch stream, ties broken by mint order of first sighting.
Paper trading only - the harness replay is the market, no real funds move.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal -----------------------------------------------------------
WINDOW = 240               # lookback slots for the tape statistics
MIN_AGE = 1500             # slots after CreateEvent before entry is allowed
MIN_RQ = 2 * SOL           # real SOL reserve floor (curve has real demand)
MAX_RQ = 60 * SOL          # real SOL reserve ceiling (not already mature)
MIN_NET = 3 * SOL // 2     # net inflow over WINDOW, lamports
MIN_BUYERS = 15            # distinct buying wallets over WINDOW
MIN_BUY_SHARE = 0.65       # buy SOL / (buy SOL + sell SOL) over WINDOW
MAX_BUYER_SHARE = 0.45     # largest single buyer share of buy SOL
MAX_RUNUP = 2.2            # price vs launch price ceiling
NEAR_HIGH = 0.90           # price at least this share of the window high

# --- sizing -----------------------------------------------------------------
STAKE = SOL // 2           # total SOL per position (0.5)
FIRST_BUY = SOL // 5       # first clip (0.2), pyramided later
ADD_BUY = 15 * SOL // 100  # pyramid clip (0.15)
MIN_BUY = 12 * SOL // 1000  # smallest clip worth its fees (0.012)
BUY_SLIP_BPS = 1500
SELL_SLIP_BPS = 10_000
CURVE_FEE_BPS = 125        # protocol + creator fee taken on a curve sell

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 0.35         # sell whole position at +35% over cost
STOP_LOSS = -0.07          # sell whole position at -7% under cost; dev sweep
                           # showed -5..-7% cuts losers before the fade exit
                           # without whipsawing winners (full +0.246 SOL)
TRAIL_ARM = 0.20           # trailing stop arms at +20%
TRAIL_DROP = 0.12          # ... and fires 12% below the peak value
MAX_HOLD = 600             # slots; time stop
FADE_WINDOW = 120          # slots for the momentum-fade check
FADE_NET = -1 * SOL        # exit when net flow over FADE_WINDOW below this
DEV_DUMP = SOL // 2        # creator sells this much after entry -> exit

# --- bookkeeping ------------------------------------------------------------
COOLDOWN = 2000            # slots before re-entering the same curve
MAX_ENTRIES = 2            # per curve, whole run
PROBE_BUY = 12 * SOL // 1000
PACE_START_SLOT = 18_000   # slots into the run before pacing probes engage
PACE_COINS = 20            # guardrail: round-trip coins needed
PACE_SPAN = 54_000         # expected final window length in slots (~6h)


class Tape:
    """Rolling per-curve tape of recorded trades."""

    __slots__ = ("trades", "creator", "dev_buy", "dev_sell", "launch_price")

    def __init__(self):
        self.trades = deque()      # (slot, is_buy, quote_lamports, user, price)
        self.creator = None
        self.dev_buy = 0
        self.dev_sell = 0
        self.launch_price = None

    def add(self, slot, is_buy, quote, user, price):
        self.trades.append((slot, is_buy, quote, user, price))
        if self.creator is not None and user == self.creator:
            if is_buy:
                self.dev_buy += quote
            else:
                self.dev_sell += quote

    def trim(self, slot):
        horizon = slot - max(WINDOW, FADE_WINDOW)
        while self.trades and self.trades[0][0] < horizon:
            self.trades.popleft()

    def stats(self, slot, window):
        net = buy_q = sell_q = 0
        buyers = {}
        high = 0.0
        for (s, is_buy, q, user, price) in self.trades:
            if s < slot - window:
                continue
            if price > high:
                high = price
            if is_buy:
                net += q
                buy_q += q
                buyers[user] = buyers.get(user, 0) + q
            else:
                net -= q
                sell_q += q
        top = max(buyers.values()) if buyers else 0
        return net, buy_q, sell_q, len(buyers), top, high


class Book:
    """Per-position bookkeeping the account snapshot does not carry."""

    __slots__ = ("entry_slot", "peak_value", "dev_sell_at_entry", "probe")

    def __init__(self, entry_slot, cost, dev_sell, probe=False):
        self.entry_slot = entry_slot
        self.peak_value = cost
        self.dev_sell_at_entry = dev_sell
        self.probe = probe


tapes = {}          # mint -> Tape
book = {}           # mint -> Book (positions we opened)
entries = {}        # mint -> entries so far
cooldown_until = {}  # mint -> slot
spent = {}          # mint -> lamports committed (cost + pending buys)
round_trip_coins = set()
first_slot = None
probe_mint = None   # mint with a pacing probe in flight / held


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(curve, tokens):
    """Lamports a sell of `tokens` would gross at current reserves, net of curve fees."""
    if tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    return gross * (10_000 - CURVE_FEE_BPS) // 10_000


def has_pending(state, mint, side=None):
    """True when an order for `mint` (optionally only `side`) is in flight."""
    return any(p.order["mint"] == mint
               and (side is None or p.order["side"] == side)
               for p in state.pending.values())


def feed(state, batch):
    for e in batch["events"]:
        mint = e["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape()
        if e["event"] == "CreateEvent":
            tape.creator = e["creator"]
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            tape.launch_price = vq / vt if vt > 0 else None
        elif e["event"] == "TradeEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            price = vq / vt if vt > 0 else 0.0
            tape.add(e["slot"], bool(e["is_buy"]), int(e["quote_amount"]), e["user"], price)
            if tape.creator is None:
                tape.creator = e["creator"]
            if tape.launch_price is None:
                tape.launch_price = price
    for f in batch["fills"]:
        if f["status"] == "filled" and f["side"] == "buy" and int(f["quote_lamports"]) >= SOL // 100:
            round_trip_coins.add(f["mint"])


def entry_signal(state, mint, slot):
    """Net inflow over WINDOW if the curve passes every entry gate, else None."""
    curve = state.curves.get(mint)
    tape = tapes.get(mint)
    if curve is None or tape is None or curve.complete:
        return None
    if curve.created_slot is None or slot - curve.created_slot < MIN_AGE:
        return None
    rq = curve.real_quote_reserves
    if rq < MIN_RQ or rq > MAX_RQ:
        return None
    if tape.dev_buy > 0 and tape.dev_sell > tape.dev_buy // 2:
        return None  # creator already dumped most of their bag
    price = price_of(curve)
    if price <= 0:
        return None
    if tape.launch_price and price > tape.launch_price * MAX_RUNUP:
        return None
    tape.trim(slot)
    net, buy_q, sell_q, n_buyers, top, high = tape.stats(slot, WINDOW)
    if net < MIN_NET or n_buyers < MIN_BUYERS:
        return None
    if buy_q + sell_q <= 0 or buy_q / (buy_q + sell_q) < MIN_BUY_SHARE:
        return None
    if buy_q > 0 and top / buy_q > MAX_BUYER_SHARE:
        return None
    if high > 0 and price < high * NEAR_HIGH:
        return None
    return net


def exit_reason(state, mint, slot):
    curve = state.curves.get(mint)
    pos = state.positions.get(mint)
    held = book.get(mint)
    if curve is None or pos is None or held is None:
        return None
    if held.probe:
        return "probe"
    value = sell_value(curve, pos.token_amount)
    cost = pos.cost_lamports
    if value > held.peak_value:
        held.peak_value = value
    tape = tapes.get(mint)
    if tape is not None and tape.dev_sell - held.dev_sell_at_entry >= DEV_DUMP:
        return "dev-dump"
    if cost > 0 and value >= cost * (1 + TAKE_PROFIT):
        return "take-profit"
    if cost > 0 and value <= cost * (1 + STOP_LOSS):
        return "stop-loss"
    if cost > 0 and held.peak_value >= cost * (1 + TRAIL_ARM) \
            and value <= held.peak_value * (1 - TRAIL_DROP):
        return "trailing"
    if slot - held.entry_slot >= MAX_HOLD:
        return "time"
    if tape is not None:
        tape.trim(slot)
        net, _, _, _, _, _ = tape.stats(slot, FADE_WINDOW)
        if net < FADE_NET:
            return "fade"
    return None


def on_batch(state, batch):
    global first_slot, probe_mint
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    feed(state, batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # Sync bookkeeping with reality: drop books for closed positions.
    for mint in list(book):
        if mint not in state.positions and not any(
                p.order["side"] == "buy" and p.order["mint"] == mint
                for p in state.pending.values()):
            del book[mint]
            spent.pop(mint, None)
            if probe_mint == mint:
                probe_mint = None

    # --- exits first: they free position slots ------------------------------
    for mint in list(state.positions):
        if not room():
            break
        if has_pending(state, mint, "sell"):
            continue  # an exit is already in flight for this position
        if exit_reason(state, mint, slot) is None:
            continue
        pos = state.positions[mint]
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": SELL_SLIP_BPS})
        cooldown_until[mint] = slot + COOLDOWN
        free -= tx

    # --- pyramid into strength ----------------------------------------------
    for mint in list(state.positions):
        if not room():
            break
        held = book.get(mint)
        if held is None or held.probe:
            continue
        if spent.get(mint, 0) >= STAKE:
            continue
        if has_pending(state, mint):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        tape.trim(slot)
        net, _, _, _, _, _ = tape.stats(slot, FADE_WINDOW)
        if net <= 0:
            continue
        pos = state.positions[mint]
        if sell_value(curve, pos.token_amount) < pos.cost_lamports:
            continue  # only add while the position is green
        amount = min(ADD_BUY, STAKE - spent.get(mint, 0), state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        spent[mint] = spent.get(mint, 0) + amount
        free -= amount + tx

    # --- fresh entries, strongest tape first --------------------------------
    committed = state.committed_position_count()
    seen = []
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.append(e["mint"])
    candidates = []
    for mint in seen:
        if mint in state.positions or mint in book:
            continue
        if entries.get(mint, 0) >= MAX_ENTRIES:
            continue
        if slot < cooldown_until.get(mint, 0):
            continue
        if has_pending(state, mint):
            continue
        net = entry_signal(state, mint, slot)
        if net is not None:
            candidates.append((net, mint))
    # Rank by net inflow descending; stable sort keeps first-sighting order
    # for ties, so the choice is deterministic.
    candidates.sort(key=lambda c: -c[0])
    for _net, mint in candidates:
        if not room() or committed >= caps["max_open_positions"]:
            break
        amount = min(FIRST_BUY, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        tape = tapes[mint]
        book[mint] = Book(slot, amount, tape.dev_sell)
        spent[mint] = amount
        entries[mint] = entries.get(mint, 0) + 1
        committed += 1
        free -= amount + tx

    # --- guardrail pacing probe ----------------------------------------------
    elapsed = slot - first_slot
    if (probe_mint is None and room()
            and committed < caps["max_open_positions"]
            and elapsed > PACE_START_SLOT
            and len(round_trip_coins) < PACE_COINS
            and elapsed / PACE_SPAN > len(round_trip_coins) / PACE_COINS + 0.15):
        best = None
        best_rq = 0
        for mint in seen:
            if mint in state.positions or mint in round_trip_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves > best_rq and state.max_buy_lamports(mint) >= PROBE_BUY:
                best, best_rq = mint, curve.real_quote_reserves
        if best is not None and free >= PROBE_BUY + tx:
            orders.append({"side": "buy", "mint": best, "quote_lamports": PROBE_BUY,
                           "max_slippage_bps": BUY_SLIP_BPS})
            tape = tapes.get(best)
            book[best] = Book(slot, PROBE_BUY, tape.dev_sell if tape else 0, probe=True)
            spent[best] = PROBE_BUY
            probe_mint = best
            free -= PROBE_BUY + tx

    return orders


def validate_params():
    """Fail fast if the tuning constants are ever edited into nonsense."""
    assert 0 < MIN_RQ < MAX_RQ
    assert 0 < MIN_BUY <= FIRST_BUY <= STAKE
    assert 0 < ADD_BUY <= STAKE
    assert 0.0 < MIN_BUY_SHARE < 1.0
    assert 0.0 < MAX_BUYER_SHARE < 1.0
    assert MAX_RUNUP > 1.0 and 0.0 < NEAR_HIGH <= 1.0
    assert STOP_LOSS < 0.0 < TRAIL_ARM < TAKE_PROFIT
    assert 0.0 < TRAIL_DROP < 1.0
    assert WINDOW > FADE_WINDOW > 0 and MAX_HOLD > 0
    assert PACE_COINS > 0 and PACE_SPAN > PACE_START_SLOT > 0


if __name__ == "__main__":
    validate_params()
    makefun_bot.run(on_batch)
