#!/usr/bin/env python3
"""Flow-riding paper trader for the pump.fun 6h replay (agent-fun/replay/v2).

Wire protocol, in one file and stdlib only: read the hello line for caps and
fees, then answer every batch with one orders reply echoing its seq. Each
batch carries events stamped with a slot; we fold them into per-mint flow
windows and decide on that slot's picture, never on wall time, so two runs
over the same tape produce byte-identical orders.

Idea: bonding-curve coins that are already liquid (real reserve big enough
that the 1%-of-reserve order cap still allows a meaningful ticket) and are
seeing broad, one-sided buying tend to keep drifting for a few minutes.
We buy a small ticket into that imbalance, then leave on a take-profit, a
stop-loss, a trailing give-back, or a time exit -- whichever comes first.
Round-trip fees are roughly 125 bps plus priority, so entries demand a
strong signal and exits do not churn. Distinct mints only, which also
serves the >=20-coin guardrail; a pacing term relaxes the entry bar late
in the window if round trips are behind schedule.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000
WINDOW_SLOTS = 54_000          # 6h at ~400ms per slot
FLOW_SLOTS = 180               # ~72s of trade flow per mint
TARGET_TICKET = 80_000_000     # 0.08 SOL
MIN_TICKET = 12_000_000        # above the 0.01 SOL round-trip floor
TAKE_PROFIT = 1.12
STOP_LOSS = 0.94
TRAIL_ARM = 1.07
TRAIL_GIVEBACK = 0.95
SOFT_HOLD_SLOTS = 450
HARD_HOLD_SLOTS = 1_200
NO_ENTRY_AFTER = 47_000        # leave room to close before the tape ends


class Mint:
    __slots__ = ("flow", "buyers", "price", "real_quote", "v_token",
                 "v_quote", "trades", "complete", "last_sell_slot")

    def __init__(self):
        self.flow = deque()        # (slot, signed quote lamports, price)
        self.buyers = deque()      # (slot, user)
        self.price = 0.0
        self.real_quote = 0
        self.v_token = 0
        self.v_quote = 0
        self.trades = 0
        self.complete = False
        self.last_sell_slot = -10**9


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.start_cash = self.cash
        self.mints = {}
        self.positions = {}        # mint -> dict(tokens, cost, entry_slot, entry_price, peak)
        self.pending = {}          # client_id -> (side, mint)
        self.traded = set()        # mints already round-tripped or in flight
        self.round_trips = 0
        self.first_slot = None
        self.seq_orders = 0

    # -- state folding -------------------------------------------------
    def mint(self, name):
        m = self.mints.get(name)
        if m is None:
            m = self.mints[name] = Mint()
        return m

    def fold(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills", []):
            got = self.pending.pop(fill.get("client_id"), None)
            if got and got[0] == "sell" and fill.get("status") == "filled":
                self.round_trips += 1
            if got and got[0] == "buy" and fill.get("status") != "filled":
                self.traded.discard(got[1])
                self.positions.pop(got[1], None)
        account = batch.get("account", {})
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        held = {}
        for p in account.get("positions", []):
            tokens = int(p["token_amount"])
            if tokens > 0:
                held[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for name in list(self.positions):
            if name not in held and not any(s == "buy" and m == name
                                            for s, m in self.pending.values()):
                del self.positions[name]
        for name, (tokens, cost) in held.items():
            pos = self.positions.get(name)
            if pos is None:
                price = self.mint(name).price or 1.0
                self.positions[name] = {"tokens": tokens, "cost": cost,
                                        "entry_slot": slot, "entry_price": price,
                                        "peak": price}
            else:
                pos["tokens"], pos["cost"] = tokens, cost
        for mark in batch.get("marks", []):
            self._reserves(self.mint(mark["mint"]), mark)
        for e in batch.get("events", []):
            m = self.mint(e["mint"])
            kind = e.get("event")
            if kind == "CompleteEvent":
                m.complete = True
                continue
            self._reserves(m, e)
            if kind != "TradeEvent":
                continue
            m.trades += 1
            quote = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if e.get("is_buy"):
                m.flow.append((e["slot"], quote, m.price))
                if e.get("user"):
                    m.buyers.append((e["slot"], e["user"]))
            else:
                m.flow.append((e["slot"], -quote, m.price))
                m.last_sell_slot = e["slot"]
            cutoff = slot - FLOW_SLOTS
            while m.flow and m.flow[0][0] < cutoff:
                m.flow.popleft()
            while m.buyers and m.buyers[0][0] < cutoff:
                m.buyers.popleft()

    @staticmethod
    def _reserves(m, src):
        try:
            m.v_token = int(src["virtual_token_reserves"])
            m.v_quote = int(src["virtual_quote_reserves"])
            m.real_quote = int(src["real_quote_reserves"])
        except (KeyError, TypeError, ValueError):
            return
        if m.v_token > 0:
            m.price = m.v_quote / m.v_token

    # -- decisions -----------------------------------------------------
    def decide(self, batch):
        slot = batch["slot"]
        elapsed = slot - (self.first_slot or slot)
        orders = []
        budget = self.caps["max_orders_per_batch"]

        # Exits first: freeing a slot matters more than a fresh entry.
        for name in sorted(self.positions):
            if len(orders) >= budget:
                break
            pos = self.positions[name]
            m = self.mints.get(name)
            if m is None or m.complete or m.price <= 0:
                continue
            if any(s == "sell" and mm == name for s, mm in self.pending.values()):
                continue
            pos["peak"] = max(pos["peak"], m.price)
            ratio = m.price / pos["entry_price"] if pos["entry_price"] else 1.0
            held_for = slot - pos["entry_slot"]
            leave = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (pos["peak"] >= pos["entry_price"] * TRAIL_ARM
                    and m.price <= pos["peak"] * TRAIL_GIVEBACK)
                or (held_for >= SOFT_HOLD_SLOTS and ratio < 1.05)
                or held_for >= HARD_HOLD_SLOTS
                or elapsed >= WINDOW_SLOTS - 600
            )
            if leave:
                orders.append(self._order("sell", name, pos["tokens"]))
        if len(orders) >= budget or elapsed >= NO_ENTRY_AFTER:
            return orders

        # Pacing: aim for ~26 distinct round trips across the window.
        done = self.round_trips + len(self.positions)
        behind = done < 26 * elapsed / WINDOW_SLOTS
        open_slots = self.caps["max_open_positions"] - len(self.positions) \
            - sum(1 for s, _ in self.pending.values() if s == "buy")
        equity_guard = self.cash > self.start_cash * 0.55
        if open_slots <= 0 or not equity_guard:
            return orders

        scored = []
        for name, m in self.mints.items():
            if name in self.traded or name in self.positions or m.complete:
                continue
            cap = m.real_quote * self.caps["max_order_bps_of_real_reserve"] // 10_000
            ticket = min(TARGET_TICKET, cap)
            if ticket < MIN_TICKET or m.trades < 8 or m.price <= 0:
                continue
            if slot - m.last_sell_slot < 15:      # someone just dumped; wait
                continue
            buy = sum(q for _, q, _ in m.flow if q > 0)
            sell = -sum(q for _, q, _ in m.flow if q < 0)
            if buy + sell <= 0:
                continue
            imbalance = buy / (buy + sell)
            net = buy - sell
            first_price = next((p for _, _, p in m.flow if p > 0), m.price)
            drift = m.price / first_price if first_price else 1.0
            breadth = len({u for _, u in m.buyers})
            # Strict by default (fees punish weak signals); only relax
            # when round-trip pacing falls behind the guardrail schedule.
            bar = 0.55 if behind else 0.72
            net_floor = 100_000_000 if behind else 500_000_000
            breadth_floor = 3 if behind else 6
            if imbalance < bar or net < net_floor or breadth < breadth_floor:
                continue
            if not 1.02 <= drift <= 1.45:         # moving, but not vertical
                continue
            score = imbalance * 2 + min(net / SOL, 3.0) + breadth * 0.05 \
                - abs(drift - 1.15)
            scored.append((-score, name, ticket))
        scored.sort()
        for _, name, ticket in scored:
            if open_slots <= 0 or len(orders) >= budget:
                break
            if self.cash < ticket + self.tx_fee:
                break
            m = self.mints[name]
            self.positions[name] = {"tokens": 0, "cost": ticket,
                                    "entry_slot": slot, "entry_price": m.price,
                                    "peak": m.price}
            self.traded.add(name)
            orders.append(self._order("buy", name, ticket))
            open_slots -= 1
        return orders

    def _order(self, side, mint, amount):
        self.seq_orders += 1
        cid = "o%d" % self.seq_orders
        self.pending[cid] = (side, mint)
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": cid, "mint": mint,
                key: str(amount), "max_slippage_bps": 600}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.fold(msg)
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
