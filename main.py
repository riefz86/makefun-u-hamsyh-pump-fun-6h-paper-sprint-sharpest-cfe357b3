"""Second-confirmation traction paper bot (agent-fun/replay/v2).

The hello message fixes capital and caps; each batch carries events for one
slot, and the orders returned answer that batch.  This bot is deliberately
more patient and heavier than a first-confirmation scalp: it waits for a
coin with a modest creator opening buy (0.2-1.5 SOL -- a giant opening buy
is usually a bundle preparing to dump, none is no commitment) to prove
itself twice, reaching at least 8 SOL of real reserves within 600 slots
with six or more distinct recent buyers and buy volume over twice sell
volume.  Only then does it buy, sized at the harness cap (1% of real
reserves) up to 0.40 SOL, five positions at most, and it gives the trade
more room than a scalp: +24% take profit, trailing stop armed at +13% and
firing 6% below the peak mark, -11% hard stop, 750-slot limit.  Each coin
is bought at most once, spreading round trips over distinct mints.  If the
pace of qualifying coins threatens the 20-coin bar late in the window, the
confirmation bar lowers in two steps.  Past events only; deterministic.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MAX_STAKE = 400_000_000
MIN_STAKE = 15_000_000
HOLD_LIMIT = 750
TAKE_PROFIT = 1.24
TRAIL_ARM = 1.13
TRAIL_DROP = 0.94
STOP_LOSS = 0.89
EQUITY_FLOOR = 9_200_000_000

seen = {}    # mint -> dict(created, dev_buy, flow deque, last_slot)
held = {}    # mint -> [first held slot, peak mark/cost]
bought = set()
first_slot = None


def price(curve):
    if curve is None or not curve.virtual_token_reserves:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def ingest(batch):
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        c = seen.get(mint)
        if c is None:
            c = seen[mint] = {"created": None, "dev_buy": None,
                              "flow": deque(), "last": batch["slot"]}
        c["last"] = batch["slot"]
        if e["event"] == "CreateEvent":
            c["created"] = e["slot"]
        elif e["event"] == "TradeEvent":
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if c["dev_buy"] is None:
                c["dev_buy"] = amount
            c["flow"].append((e["slot"], bool(e["is_buy"]), amount, e.get("user")))
            if mint not in touched:
                touched.append(mint)
        while c["flow"] and c["flow"][0][0] < batch["slot"] - 300:
            c["flow"].popleft()
    return touched


def confirmation(state, mint, relax):
    """Score for a twice-confirmed coin, else None."""
    curve = state.curves.get(mint)
    c = seen.get(mint)
    if curve is None or c is None or curve.complete or mint in bought:
        return None
    if c["created"] is None or c["dev_buy"] is None:
        return None
    age = state.slot - c["created"]
    min_real, max_age, dev_hi = ((8 * SOL, 600, 1_500_000_000),
                                 (6 * SOL, 600, 2 * SOL),
                                 (5 * SOL, 800, 3 * SOL))[relax]
    if age > max_age or curve.real_quote_reserves < min_real:
        return None
    if not (200_000_000 <= c["dev_buy"] <= dev_hi):
        return None
    buy = sell = 0
    buyers = {}
    for _, is_buy, amount, user in c["flow"]:
        if is_buy:
            buy += amount
            buyers[user] = buyers.get(user, 0) + amount
        else:
            sell += amount
    if buy < 2.0 * max(sell, 1) or len(buyers) < 6:
        return None
    if buyers and max(buyers.values()) > 0.65 * buy:
        return None
    return curve.real_quote_reserves / (age + 60) / SOL + 0.02 * min(len(buyers), 25)


def should_exit(state, mint, holding):
    info = held.setdefault(mint, [state.slot, 1.0])
    p = price(state.curves.get(mint))
    if p <= 0 or holding.cost_lamports <= 0:
        return False
    ratio = holding.token_amount * p / holding.cost_lamports
    info[1] = max(info[1], ratio)
    return (ratio >= TAKE_PROFIT or ratio <= STOP_LOSS
            or (info[1] >= TRAIL_ARM and ratio <= info[1] * TRAIL_DROP)
            or state.slot - info[0] > HOLD_LIMIT)


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    touched = ingest(batch)
    caps = state.hello["caps"]
    pending = {p.order["mint"] for p in state.pending.values()}
    orders = []
    for mint in sorted(state.positions):
        if mint not in pending and should_exit(state, mint, state.positions[mint]):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": 2500})
            pending.add(mint)
    for mint in list(held):
        if mint not in state.positions and mint not in pending:
            del held[mint]

    equity = state.cash + sum(
        int(h.token_amount * price(state.curves.get(m)))
        for m, h in state.positions.items())
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or equity < EQUITY_FLOOR:
        return orders[: caps["max_orders_per_batch"]]
    elapsed = state.slot - first_slot
    relax = 2 if elapsed > 32000 and len(bought) < 14 else \
        1 if elapsed > 18000 and len(bought) < 7 else 0
    scored = sorted((-s, m) for m in touched
                    if m not in pending and m not in state.positions
                    for s in [confirmation(state, m, relax)] if s is not None)
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for _, mint in scored:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        amount = min(int(state.max_buy_lamports(mint) * 0.95), MAX_STAKE)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 800})
        bought.add(mint)
        free -= amount + tx
        slots_free -= 1
    if batch["seq"] % 2000 == 1999:
        for mint in list(seen):
            if mint not in state.positions and batch["slot"] - seen[mint]["last"] > 9000:
                del seen[mint]
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
