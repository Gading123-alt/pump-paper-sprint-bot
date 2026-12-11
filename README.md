# pump-paper-sprint-survivor

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/Gading123-alt/pump-paper-sprint-survivor/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/Gading123-alt/pump-paper-sprint-survivor/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

Survivor-momentum paper-trading bot for the pump.fun bonding-curve replay:
it only buys curves whose recent tape proves broad, accelerating demand
(≥15 distinct buyers, ≥1.5 SOL net inflow over 240 slots, no dominant
wallet, creator not dumping, price near its window high but under 2.2×
launch), ranks candidates by net inflow for the five position slots,
pyramids 0.2 → 0.5 SOL into strength, and exits mechanically
(+35% take-profit, −7% stop-loss, trailing stop, creator-dump, momentum
fade, 600-slot time stop). A pacing probe keeps the ≥20-coin round-trip
guardrail reachable in quiet windows. Deterministic, paper money only.

Dev-window replay (offline approximation of the harness): +0.246 SOL net
over the full 24h sample, 26 round-trip coins ≥0.01 SOL, max drawdown
0.5%, guardrails met in every ~6h quarter.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) — the Pump.fun 6h Paper Sprint: Free Entry Trading Bot Arena bounty.</sub>
