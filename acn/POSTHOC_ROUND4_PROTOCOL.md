# Post hoc round 4 (draft 5 reviews): rules fixed before running

Status: APPROVED by Varma 2026-11-28 (R4a, R4b, R4c, R4d). Labelled post hoc and explanatory in the paper. The base protocol, amendments 1 to 4 and round 3 are unchanged. Every result is reported whatever the outcome.

## R4a: CE-MPC on the real T2 instances (closes S1, X M5 in part)
- Scheduler: `mpc_ce` (CE-MPC), frozen tuned settings from `results/TUNING_FROZEN.json`. No retuning.
- Data: the hash-locked T2 instances and seeds (ACN 700000 to 700199, Palo Alto 730000 to 730199). Same cells as Table 4(a) and Fig 4(b): reference (M = 3, δ = 2, ρ = 0.95), and ρ = 1.15 at δ = 1 and δ = 4.
- Output: mean avoidable residual and avoidable misses per 100. Paired site-day clustered 95% intervals (10,000 resamples, seed 780500) for three steps: planning (CE-MPC − CE-LLF), shared hedging (Shared-rate − CE-MPC) and targeting (Targeted − Shared-rate).
- Wording rule fixed now: the paper credits each reduction to the step whose paired interval excludes zero. If no single step does, the paper says "combined".

## R4b: Shared-rate MPC with γ = 0 (closes D3)
- Scheduler: `pop_mpc` with γ = 0, everything else frozen. Seeds 760000 to 760199 (the guard-study block), the same cells as Table 4(c).
- Output: residual and avoidable misses, guard on minus off. Also Targeted (γ = 0) minus Shared-rate (γ = 0), paired and clustered.

## R4c: reconstruction-proxy sensitivity (D9). Varma decides whether to run.
- ACN: remaining need at 17:00 = delivered session energy minus energy delivered by 17:00 (instead of kWhRequested). Recompute the T1 30-minute share and the T2 reference cell for CE-LLF, Shared-rate and Targeted.
- Palo Alto: constant-power delivery at P_i = 6 kW from plug-in until the session energy is met, then idle. Same outputs.
- Report the change against the hash-locked values. The registered results stay primary.

## R4d: analysis of existing rows (no simulation)
- Oracle R*/need, Oracle misses and residual over the recoverable part, from `bound` rows (S2).
- Realized limit excess on the T2 runs, from `violation_count` and `violation_kwslot` (D6).
- Direct paired Shared − Targeted clustered intervals on the T2 seeds: reference, ρ = 1.15 at 15 and 60 min, and their change (D11).
- Clustered CIs for the s = 0 replicate shares 0.26 and 0.45 (D10).
- Held-out S1/S2 fixed-comparator contrast (Shared-rate at every delay) on seeds 500000 to 500199 (D12).
- Max absolute deviation for Prop 1 and Prop 2 from the Fig 2 data (S8).
- (W, γ) table from `TUNING_FROZEN.json` (D2).

## Order and cost
- R4d first (minutes, local).
- Then R4a and R4b in one run (local CPU; about the same size as round 3).
- R4c only on Varma's yes.
- No paid API spend.
