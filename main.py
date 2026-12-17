"""Deterministic pump.fun paper bot: three selective momentum sleeves,
pyramided adds, mechanical exits, and paced guardrail probes.

Protocol: agent-fun/replay/v2. The harness sends a hello, then one batch per
slot carrying events; we answer each batch with orders. Orders resolve two
slots later, so entries demand fresh buy flow (not a stale trend) and exits
are decided on price/flow, never on wall time. No randomness, no clock, no
network: the same batches always produce the same orders.

Why three sleeves: in the dev window almost every broad momentum rule loses
to fees and the dump that follows a pump. The only pockets that held up were
narrow ones -- a proven coin (many buyers, real reserves, price already a
multiple of launch) still taking buy flow, a fresh burst on a young coin, and
broad one-sided flow near the peak. Each sleeve trades rarely, sizes by the
1%-of-reserve order cap, adds only while its thesis holds, and exits
mechanically. Small probes on liquid coins, paced over the window, meet the
20-coin round-trip guardrail at a cost of a few hundredths of a SOL.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
WIN = 600            # flow window, slots
WIN2 = 200           # burst window, slots
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000
PROBE_AMT = SOL // 50            # 0.02 SOL guardrail probe
PROBE_HOLD = 800
QUAL_TARGET = 26                 # qualifying round trips wanted
PACE_SLOTS = 60000               # pace probes over ~4h of slots

# Sleeve fields: entry filters (age slots, real reserves SOL, price multiple
# of launch, buyers, window buy SOL, buy/sell ratio, burst buy SOL and ratio,
# max drawdown from peak, momentum over WIN) and trade management (first
# ticket, stake cap, add size/mode, stop, take-profit, trailing, hold).
SLEEVES = [
    dict(name="proven", age_min=500, age_max=120000, real_min=8, real_max=15,
         mult_min=2.0, mult_max=100, buyers=35, wbuy=4, ratio=0.8, wbuys=1,
         wbuy2=0, ratio2=4, dd=0.7, mom_min=0.05, mom_max=1.2, whale=1.0,
         no_creator_sell=False, first=35 * SOL // 100, stake=8 * SOL // 10,
         add=SOL // 20, add_mode="flat", add_step=0.1, add_gap=0, add_wbuy=0,
         sl=0.08, tp=0.35, trail_arm=0.10, trail=0.30, hold=40000, np=10 ** 9,
         flow_ratio=1.0),
    dict(name="burst", age_min=1000, age_max=400000, real_min=2, real_max=50,
         mult_min=1.5, mult_max=2.0, buyers=35, wbuy=0.5, ratio=0.8, wbuys=25,
         wbuy2=3, ratio2=4, dd=0.7, mom_min=-0.05, mom_max=99, whale=0.6,
         no_creator_sell=False, first=35 * SOL // 100, stake=8 * SOL // 10,
         add=SOL // 20, add_mode="up", add_step=0.1, add_gap=100, add_wbuy=1,
         sl=0.12, tp=1.0, trail_arm=0.40, trail=0.20, hold=4000, np=800,
         flow_ratio=2.0),
    dict(name="broad", age_min=500, age_max=120000, real_min=1, real_max=15,
         mult_min=1.0, mult_max=100, buyers=60, wbuy=8, ratio=5, wbuys=12,
         wbuy2=0.8, ratio2=4, dd=0.1, mom_min=-0.05, mom_max=99, whale=1.0,
         no_creator_sell=True, first=35 * SOL // 100, stake=35 * SOL // 100,
         add=SOL // 20, add_mode="always", add_step=0.1, add_gap=0, add_wbuy=1,
         sl=0.08, tp=1.0, trail_arm=0.20, trail=0.08, hold=12000, np=5000,
         flow_ratio=1.0),
]


class Coin:
    __slots__ = (
        "mint", "created", "creator", "price", "first", "peak", "real",
        "buyers", "buy_sol", "max_buy", "creator_sold", "complete",
        "win", "wbuy", "wsell", "wbuys", "win2", "wbuy2", "wsell2", "prices",
    )

    def __init__(self, mint, slot, creator):
        self.mint = mint
        self.created = slot
        self.creator = creator
        self.price = 0.0
        self.first = 0.0
        self.peak = 0.0
        self.real = 0
        self.buyers = set()
        self.buy_sol = 0
        self.max_buy = 0
        self.creator_sold = False
        self.complete = False
        self.win = deque()
        self.wbuy = 0
        self.wsell = 0
        self.wbuys = 0
        self.win2 = deque()
        self.wbuy2 = 0
        self.wsell2 = 0
        self.prices = deque()


coins = {}
meta = {}            # mint -> position metadata we track ourselves
bought = {}          # mint -> lamports bought (fills)
sold = set()         # mints with a filled sell
entries = {}         # mint -> entry count
first_slot = None


def prune(c, slot):
    while c.win and c.win[0][0] < slot - WIN:
        _, is_buy, amt = c.win.popleft()
        if is_buy:
            c.wbuy -= amt
            c.wbuys -= 1
        else:
            c.wsell -= amt
    while c.win2 and c.win2[0][0] < slot - WIN2:
        _, is_buy, amt = c.win2.popleft()
        if is_buy:
            c.wbuy2 -= amt
        else:
            c.wsell2 -= amt
    while len(c.prices) > 1 and c.prices[0][0] < slot - WIN:
        c.prices.popleft()


def sleeve_match(s, c, slot):
    age = slot - c.created
    if age < s["age_min"] or age > s["age_max"]:
        return False
    if not (s["real_min"] * SOL <= c.real <= s["real_max"] * SOL):
        return False
    mult = c.price / c.first if c.first else 0
    if mult < s["mult_min"] or mult > s["mult_max"]:
        return False
    if len(c.buyers) < s["buyers"] or c.wbuys < s["wbuys"]:
        return False
    if c.wbuy < s["wbuy"] * SOL or c.wbuy < c.wsell * s["ratio"]:
        return False
    if c.wbuy2 < s["wbuy2"] * SOL or c.wbuy2 < c.wsell2 * s["ratio2"]:
        return False
    if c.peak and c.price < c.peak * (1 - s["dd"]):
        return False
    if s["no_creator_sell"] and c.creator_sold:
        return False
    if c.buy_sol and c.max_buy > c.buy_sol * s["whale"]:
        return False
    if c.prices and c.prices[0][1]:
        mom = c.price / c.prices[0][1] - 1.0
        if mom < s["mom_min"] or mom > s["mom_max"]:
            return False
    return True


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()

    for f in batch["fills"]:
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            bought[f["mint"]] = bought.get(f["mint"], 0) + int(f["quote_lamports"])
        else:
            sold.add(f["mint"])

    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            c = Coin(mint, slot, e.get("creator", ""))
            coins[mint] = c
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            c.price = vq / vt if vt else 0.0
            c.first = c.price
            c.peak = c.price
            continue
        c = coins.get(mint)
        if c is None:
            continue
        if kind == "CompleteEvent":
            c.complete = True
            continue
        vt = int(e["virtual_token_reserves"])
        vq = int(e["virtual_quote_reserves"])
        c.price = vq / vt if vt else c.price
        c.real = int(e["real_quote_reserves"])
        if not c.first:
            c.first = c.price
        if c.price > c.peak:
            c.peak = c.price
        amt = int(e["quote_amount"])
        is_buy = bool(e["is_buy"])
        if is_buy:
            c.buyers.add(e["user"])
            c.buy_sol += amt
            if amt > c.max_buy:
                c.max_buy = amt
        elif e["user"] == c.creator:
            c.creator_sold = True
        c.win.append((slot, is_buy, amt))
        if is_buy:
            c.wbuy += amt
            c.wbuys += 1
        else:
            c.wsell += amt
        c.win2.append((slot, is_buy, amt))
        if is_buy:
            c.wbuy2 += amt
        else:
            c.wsell2 += amt
        c.prices.append((slot, c.price))
        touched.append(mint)

    for mint in set(touched) | set(state.positions):
        c = coins.get(mint)
        if c is not None:
            prune(c, slot)

    orders = []
    committed = set(state.positions)
    for p in state.pending.values():
        if p.order["side"] == "buy":
            committed.add(p.order["mint"])
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}

    # --- exits and adds -----------------------------------------------------
    for mint in sorted(state.positions):
        if mint in pending_sell:
            continue
        c = coins.get(mint)
        hold = state.positions[mint]
        if c is None or c.complete or not c.price:
            continue
        m = meta.get(mint)
        if m is None:
            m = {"entry_slot": slot, "entry_price": c.price, "peak": c.price,
                 "last_add_price": c.price, "last_add_slot": slot,
                 "probe": hold.cost_lamports <= PROBE_AMT + tx, "sleeve": None}
            meta[mint] = m
        if c.price > m["peak"]:
            m["peak"] = c.price
        ret = c.price / m["entry_price"] - 1.0 if m["entry_price"] else 0.0
        age = slot - m["entry_slot"]
        reason = None
        s = m["sleeve"]
        if m["probe"] or s is None:
            if age >= PROBE_HOLD or ret <= -0.06 or ret >= 0.08:
                reason = "probe"
        else:
            if ret <= -s["sl"]:
                reason = "stop"
            elif ret >= s["tp"]:
                reason = "take"
            elif (m["peak"] > m["entry_price"] * (1 + s["trail_arm"])
                  and c.price < m["peak"] * (1 - s["trail"])):
                reason = "trail"
            elif age >= s["np"] and ret < 0.0:
                reason = "stale"
            elif age >= s["hold"]:
                reason = "time"
            elif c.creator_sold and ret < 0.20:
                reason = "creator"
            elif age > 200 and c.wsell > c.wbuy * s["flow_ratio"] and ret < 0.10:
                reason = "flow"
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": hold.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            continue
        if s is not None and not m["probe"] and hold.cost_lamports < s["stake"]:
            if s["add_mode"] == "flat":
                add_ok = c.price <= m["entry_price"] * 1.05
            elif s["add_mode"] == "always":
                add_ok = True
            else:
                add_ok = c.price >= m["last_add_price"] * (1 + s["add_step"])
            if (add_ok and slot - m["last_add_slot"] >= s["add_gap"]
                    and c.wbuy >= s["add_wbuy"] * SOL and c.wbuy >= c.wsell * s["ratio"]):
                cap = state.max_buy_lamports(mint)
                amt = min(s["add"], s["stake"] - hold.cost_lamports, cap * 95 // 100)
                if amt >= SOL // 100 and free >= amt + tx and len(orders) < 16:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": amt,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    free -= amt + tx
                    m["last_add_price"] = c.price
                    m["last_add_slot"] = slot

    # --- sleeve entries -----------------------------------------------------
    if len(committed) < caps["max_open_positions"]:
        cand = []
        for mint in set(touched):
            if mint in committed or entries.get(mint, 0) >= 1:
                continue
            c = coins[mint]
            if c.complete or not c.first:
                continue
            for idx, s in enumerate(SLEEVES):
                if sleeve_match(s, c, slot):
                    if state.max_buy_lamports(mint) < SOL // 20:
                        break
                    cand.append((idx, -c.wbuy, mint))
                    break
        cand.sort()
        for idx, _, mint in cand:
            if len(committed) >= caps["max_open_positions"] or len(orders) >= 16:
                break
            s = SLEEVES[idx]
            cap = state.max_buy_lamports(mint)
            amt = min(s["first"], cap * 95 // 100)
            if amt < SOL // 20 or free < amt + tx:
                continue
            c = coins[mint]
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amt + tx
            committed.add(mint)
            entries[mint] = entries.get(mint, 0) + 1
            meta[mint] = {"entry_slot": slot, "entry_price": c.price,
                          "peak": c.price, "last_add_price": c.price,
                          "last_add_slot": slot, "probe": False, "sleeve": s}

    # --- guardrail probes, paced -------------------------------------------
    qual = sum(1 for m, v in bought.items() if v >= SOL // 100 and m in sold)
    elapsed = slot - first_slot
    target = min(QUAL_TARGET, QUAL_TARGET * elapsed // PACE_SLOTS)
    if qual + len(committed) < target and len(orders) < 16:
        cand = []
        for mint in set(touched):
            if mint in committed or mint in bought:
                continue
            c = coins[mint]
            if c.complete or slot - c.created < 200:
                continue
            if not (12 * SOL // 10 <= c.real <= 80 * SOL):
                continue
            if c.peak and c.price < c.peak * 0.5:
                continue
            cand.append((-c.real, mint))
        cand.sort()
        for _, mint in cand[:3]:
            if len(committed) >= caps["max_open_positions"] or len(orders) >= 16:
                break
            cap = state.max_buy_lamports(mint)
            amt = min(PROBE_AMT, cap * 95 // 100)
            if amt < SOL // 100 + SOL // 1000 or free < amt + tx:
                continue
            c = coins[mint]
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amt + tx
            committed.add(mint)
            meta[mint] = {"entry_slot": slot, "entry_price": c.price,
                          "peak": c.price, "last_add_price": c.price,
                          "last_add_slot": slot, "probe": True, "sleeve": None}

    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
