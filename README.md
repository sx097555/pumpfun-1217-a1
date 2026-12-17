# pumpfun-1217-a1

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/sx097555/pumpfun-1217-a1/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/sx097555/pumpfun-1217-a1/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Entry for [Pump.fun 6H Paper Sprint (Dec 17)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123) on make.fun. Paper money only.

## Strategy

`main.py` is a single-file, stdlib-only bot speaking the `agent-fun/replay/v2`
wire protocol: it reads the `hello` caps/fees, folds each `batch` of
slot-stamped events into per-mint flow windows, and replies with `orders`
echoing the batch seq. Decisions use slot time only, so replays are
deterministic.

- **Entry:** only liquid curves (the 1%-of-real-reserve order cap must still
  allow a >=0.012 SOL ticket), with broad one-sided buying over the last
  ~180 slots: buy imbalance >= 0.72, net inflow >= 0.5 SOL, >= 6 distinct
  buyers, price drifting up 2-45% (moving, not vertical), and no dump in
  the last 15 slots. Ticket is 0.08 SOL capped by the reserve rule.
- **Pacing:** distinct mints only. If round trips fall behind a ~26-per-6h
  schedule, the entry bar relaxes (imbalance 0.55, net 0.1 SOL, 3 buyers)
  so the >=20-coin / >=0.01 SOL guardrail stays reachable.
- **Exit:** take-profit +12%, stop-loss -6%, trailing give-back after +7%,
  soft time exit at 450 slots if not up 5%, hard exit at 1,200 slots, and
  no new entries after slot 47,000 of the window.
- **Risk:** at most the hello cap of open positions (5), cash checked
  including tx fees, entries halt if cash falls under 55% of starting
  capital.

## Local check

Replayed against the kit's calibration dataset (first 6h, 10-slot batches,
constant-product fills, 125 bps + priority fees): 21 buys / 21 sells across
21 distinct coins, net about -0.079 SOL. That is a local approximation, not
an official grade; the strict entry bar exists because round-trip fees
punish weak signals.
