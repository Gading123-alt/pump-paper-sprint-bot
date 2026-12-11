"""Survivor-momentum paper bot for the pump.fun 6h replay arena.

Idea: most pump.fun coins die in their first minutes. The ones still
standing after ~1500 slots with broad, one-sided buying are the survivors
worth riding. This bot waits for that proof, ranks qualifiers by fresh
net inflow, pyramids into strength, and leaves on mechanical exits:
take-profit, stop-loss, a trailing stop once well in profit, a creator
dump, fading momentum, or a hard time stop. A pacing probe relaxes the
entry bar late in the window if too few coins have round-tripped, so the
20-coin guardrail is met without forcing bad trades early.

Deterministic: no clock, no environment, no randomness; every decision
is a pure function of the hello/batch/orders stream. Prices are quoted
in lamports per raw token unit from the curve's virtual reserves.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal -----------------------------------------------------------
MIN_AGE_SLOTS = 1500            # coin must have survived this long
MIN_RESERVE_SOL = 2.0           # real quote reserve band, in SOL
MAX_RESERVE_SOL = 60.0
WINDOW_SLOTS = 240              # lookback for flow statistics
MIN_NET_INFLOW_SOL = 1.5        # buys minus sells over the window
MIN_BUYERS = 15                 # distinct buyers over the window
MIN_BUY_SHARE = 0.65            # buy SOL / (buy SOL + sell SOL)
MAX_TOP_BUYER_SHARE = 0.45      # largest single buyer / all buy SOL
MIN_PRICE_VS_HIGH = 0.90        # price must sit near the window high
MAX_PRICE_VS_LAUNCH = 2.2       # ...but not already mooned from launch
CREATOR_DUMP_SOL = 0.05         # creator selling this much = dumped

# --- sizing -----------------------------------------------------------------
MAX_POSITIONS = 5
FIRST_BUY_SOL = 0.2
MAX_INVESTED_SOL = 0.5
ADD_BUY_SOL = 0.15
ADD_MIN_GAIN = 0.10             # pyramid only into +10% strength
ADD_COOLDOWN_SLOTS = 60
MIN_ORDER_SOL = 0.01            # guardrail round-trip floor
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 8000

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 0.25
STOP_LOSS = -0.05
TRAIL_ARM = 0.15                # trailing stop arms at +15%
TRAIL_DROP = 0.08               # ...and exits 8% below the peak price
TIME_STOP_SLOTS = 600
FADE_NET_INFLOW_SOL = -0.25     # window flow at/below this = momentum gone
FADE_MIN_HOLD_SLOTS = 120       # give a fresh entry time before fade exits
REENTRY_COOLDOWN_SLOTS = 300

# --- pacing probe -----------------------------------------------------------
PROBE_AFTER_SLOTS = 20000       # start checking pace this far in
PROBE_TARGET_COINS = 24         # aim a little past the 20-coin guardrail
PROBE_BUY_SOL = 0.05
PROBE_MIN_INFLOW_SOL = 0.5
PROBE_MIN_BUYERS = 8
PROBE_MIN_AGE_SLOTS = 600


class Coin:
    """Everything tracked about one mint: flow window, prices, our trade."""

    __slots__ = (
        "mint", "created_slot", "creator", "launch_price", "price",
        "trades", "creator_sold", "complete",
        "entry_slot", "invested", "peak_price", "last_add_slot",
        "exit_slot", "blacklisted", "bought_total",
    )

    def __init__(self, mint, created_slot, creator, launch_price):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.launch_price = launch_price
        self.price = launch_price
        self.trades = deque()       # (slot, user, is_buy, sol, price)
        self.creator_sold = 0.0
        self.complete = False
        self.entry_slot = None      # slot our current position opened
        self.invested = 0.0         # SOL sent into the current position
        self.peak_price = 0.0
        self.last_add_slot = -10**9
        self.exit_slot = None
        self.blacklisted = False
        self.bought_total = 0.0     # lifetime SOL bought (guardrail pace)


coins = {}
first_slot = None
round_tripped = set()


def curve_price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def ingest(state, batch):
    """Fold this batch's events into the per-coin trackers."""
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            price = curve_price(int(e["virtual_quote_reserves"]),
                                int(e["virtual_token_reserves"]))
            coins[mint] = Coin(mint, e["slot"], e.get("creator"), price)
            continue
        coin = coins.get(mint)
        if coin is None:
            price = curve_price(int(e.get("virtual_quote_reserves", 0)),
                                int(e.get("virtual_token_reserves", 0)))
            coin = Coin(mint, None, e.get("creator"), price)
            coins[mint] = coin
        if kind == "CompleteEvent":
            coin.complete = True
            continue
        # TradeEvent
        price = curve_price(int(e["virtual_quote_reserves"]),
                            int(e["virtual_token_reserves"]))
        if price > 0:
            coin.price = price
            if coin.launch_price <= 0:
                coin.launch_price = price
        sol = int(e["sol_amount"]) / SOL
        coin.trades.append((e["slot"], e["user"], bool(e["is_buy"]), sol, price))
        if not e["is_buy"] and coin.creator is not None and e["user"] == coin.creator:
            coin.creator_sold += sol
        touched.append(mint)
    # prune flow windows of touched coins
    cutoff = slot - WINDOW_SLOTS
    for mint in touched:
        trades = coins[mint].trades
        while trades and trades[0][0] < cutoff:
            trades.popleft()
    return touched


def window_stats(coin):
    """Flow statistics over the trailing window for one coin."""
    buy_sol = 0.0
    sell_sol = 0.0
    buyers = {}
    high = 0.0
    for _slot, user, is_buy, sol, price in coin.trades:
        if price > high:
            high = price
        if is_buy:
            buy_sol += sol
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
    top_buyer = max(buyers.values()) if buyers else 0.0
    return {
        "net": buy_sol - sell_sol,
        "buy_sol": buy_sol,
        "sell_sol": sell_sol,
        "buyers": len(buyers),
        "top_share": (top_buyer / buy_sol) if buy_sol > 0 else 1.0,
        "high": high,
    }


def qualifies(state, coin, slot, probe):
    """Entry signal; returns window net inflow when it passes, else None."""
    if coin.complete or coin.blacklisted or coin.created_slot is None:
        return None
    if coin.exit_slot is not None and slot - coin.exit_slot < REENTRY_COOLDOWN_SLOTS:
        return None
    age = slot - coin.created_slot
    if age < (PROBE_MIN_AGE_SLOTS if probe else MIN_AGE_SLOTS):
        return None
    curve = state.curves.get(coin.mint)
    if curve is None:
        return None
    reserve = curve.real_quote_reserves / SOL
    if reserve < MIN_RESERVE_SOL or reserve > MAX_RESERVE_SOL:
        return None
    if coin.creator_sold >= CREATOR_DUMP_SOL:
        return None
    stats = window_stats(coin)
    if stats["net"] < (PROBE_MIN_INFLOW_SOL if probe else MIN_NET_INFLOW_SOL):
        return None
    if stats["buyers"] < (PROBE_MIN_BUYERS if probe else MIN_BUYERS):
        return None
    total = stats["buy_sol"] + stats["sell_sol"]
    if total <= 0 or stats["buy_sol"] / total < MIN_BUY_SHARE:
        return None
    if stats["top_share"] > MAX_TOP_BUYER_SHARE:
        return None
    if stats["high"] > 0 and coin.price < MIN_PRICE_VS_HIGH * stats["high"]:
        return None
    if coin.launch_price > 0 and coin.price > MAX_PRICE_VS_LAUNCH * coin.launch_price:
        return None
    return stats["net"]


def position_gain(state, coin):
    """Mark-to-market gain of the held position, or None when flat."""
    holding = state.positions.get(coin.mint)
    if holding is None or holding.token_amount <= 0 or holding.cost_lamports <= 0:
        return None
    entry_price = holding.cost_lamports / holding.token_amount
    if entry_price <= 0 or coin.price <= 0:
        return None
    return coin.price / entry_price - 1.0


def exit_reason(state, coin, slot):
    """Mechanical exit checks for a held coin; reason string or None."""
    gain = position_gain(state, coin)
    if gain is None:
        return None
    if coin.price > coin.peak_price:
        coin.peak_price = coin.price
    if coin.creator_sold >= CREATOR_DUMP_SOL:
        return "dev-dump"
    if gain >= TAKE_PROFIT:
        return "take-profit"
    if gain <= STOP_LOSS:
        return "stop-loss"
    if gain >= TRAIL_ARM and coin.peak_price > 0:
        if coin.price <= coin.peak_price * (1.0 - TRAIL_DROP):
            return "trailing-stop"
    if coin.entry_slot is not None and slot - coin.entry_slot >= TIME_STOP_SLOTS:
        return "time-stop"
    held_slots = slot - coin.entry_slot if coin.entry_slot is not None else 0
    stats = window_stats(coin)
    if (stats["net"] <= FADE_NET_INFLOW_SOL and gain < TRAIL_ARM
            and held_slots >= FADE_MIN_HOLD_SLOTS):
        return "momentum-fade"
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = ingest(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room_for(amount_lamports):
        return (len(orders) < caps["max_orders_per_batch"]
                and free >= amount_lamports + tx)

    # 1) exits first: free the slot and the cash before considering entries
    for mint in sorted(state.positions):
        coin = coins.get(mint)
        if coin is None:
            continue
        if coin.entry_slot is None:
            coin.entry_slot = slot
            coin.peak_price = coin.price
        reason = exit_reason(state, coin, slot)
        if reason is None:
            continue
        holding = state.positions[mint]
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        })
        coin.exit_slot = slot
        coin.entry_slot = None
        coin.invested = 0.0
        coin.peak_price = 0.0
        if reason in ("stop-loss", "dev-dump"):
            coin.blacklisted = True
        if coin.bought_total >= MIN_ORDER_SOL:
            round_tripped.add(mint)
        free -= tx

    # 2) pyramid adds into held winners still showing strength
    for mint in sorted(state.positions):
        coin = coins.get(mint)
        if coin is None or coin.entry_slot is None or coin.complete:
            continue
        if coin.invested >= MAX_INVESTED_SOL:
            continue
        if slot - coin.last_add_slot < ADD_COOLDOWN_SLOTS:
            continue
        gain = position_gain(state, coin)
        if gain is None or gain < ADD_MIN_GAIN:
            continue
        if window_stats(coin)["net"] <= 0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(int(ADD_BUY_SOL * SOL), cap,
                     int((MAX_INVESTED_SOL - coin.invested) * SOL))
        if amount < int(MIN_ORDER_SOL * SOL) or not room_for(amount):
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        coin.invested += amount / SOL
        coin.bought_total += amount / SOL
        coin.last_add_slot = slot
        free -= amount + tx

    # 3) fresh entries, ranked by window net inflow
    held = state.committed_position_count()
    # positions sold above still count as committed until fills land;
    # that only ever makes us one batch more conservative.
    slots_open = min(MAX_POSITIONS, caps["max_open_positions"]) - held
    if slots_open > 0:
        elapsed = slot - first_slot
        probe = (elapsed >= PROBE_AFTER_SLOTS
                 and len(round_tripped) + held < PROBE_TARGET_COINS)
        ranked = []
        for mint in set(touched):
            if mint in state.positions:
                continue
            coin = coins[mint]
            net = qualifies(state, coin, slot, probe=False)
            if net is None and probe:
                net = qualifies(state, coin, slot, probe=True)
                if net is not None:
                    ranked.append((net, mint, True))
                continue
            if net is not None:
                ranked.append((net, mint, False))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        for _net, mint, is_probe in ranked:
            if slots_open <= 0:
                break
            coin = coins[mint]
            cap = state.max_buy_lamports(mint)
            want = PROBE_BUY_SOL if is_probe else FIRST_BUY_SOL
            amount = min(int(want * SOL), cap)
            if amount < int(MIN_ORDER_SOL * SOL) or not room_for(amount):
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            coin.entry_slot = slot
            coin.invested = amount / SOL
            coin.bought_total += amount / SOL
            coin.peak_price = coin.price
            coin.last_add_slot = slot
            free -= amount + tx
            slots_open -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
