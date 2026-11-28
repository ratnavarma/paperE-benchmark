# Post hoc round 5: common-settings ladder and two real-data baselines (rules fixed before running)

Status: APPROVED by Varma 2026-11-28 ("Also run baselines"). Labelled post hoc and explanatory. The base protocol, amendments 1 to 4 and rounds 3 and 4 are unchanged. Every result is reported whatever the outcome.

Why: the round-4 reviews of draft 7 found that the tuned settings differ across ladder steps in the tight cells, and that the registered secondary contrast compares Targeted MPC with the guard on (15 min) against off (60 min). Both scoring reviewers asked for real-data baselines beyond CE-LLF.

## Data and cells
- **Data:** the hash-locked T2 instances and seeds, ACN 700000 to 700199 and Palo Alto 730000 to 730199. The instance-identity check against the registered rows must pass first.
- **Cells:**
  - reference (M = 3, δ = 2, ρ = 0.95);
  - tight 15 min (M = 3, δ = 1, ρ = 1.15);
  - tight 60 min (M = 3, δ = 4, ρ = 1.15).

## Schedulers (settings fixed here)
- **Common-settings ladder.** Every MPC uses W = 24, m = 0 and γ = 0. CE-MPC uses k = 0.
  1. CE-LLF (registered rows, unchanged).
  2. CE-MPC (`mpc_ce_w24`: W forced to 24, otherwise frozen).
  3. Shared-rate MPC with γ = 0 (`pop_mpc_g0`: the frozen W is already 24 in all three cells).
  4. Targeted MPC with γ = 0 (`guarded_mpc_e1_g0`: the frozen W is already 24 in all three cells).
- **Baselines:**
  - Smoothed LLF (`sllf`, certainty-equivalent, as in the earlier synthetic check).
  - Flat-margin CE-MPC (`mpc_ce_m1`: W = 24, k = 0, m = 1 unit, the smallest non-zero margin in the tuning grid).

## Outputs
- Mean avoidable residual (kWh per 100), avoidable misses per 100 and total misses per 100, for every scheduler.
- Paired, site-day clustered 95% intervals (10,000 resamples, seed 790500) for:
  - **planning:** CE-LLF − CE-MPC(W24);
  - **shared hedging:** CE-MPC(W24) − Shared(γ0);
  - **targeting:** Shared(γ0) − Targeted(γ0);
  - each baseline minus Targeted(γ0);
  - each baseline minus CE-LLF.
- The secondary-contrast analogue under common settings: the Shared(γ0) share of Targeted(γ0)'s gain over CE-LLF at 15 and 60 minutes under ρ = 1.15, and their difference, with clustered intervals.

## Wording rule (fixed now)
- The paper credits a step only where its paired clustered interval excludes zero, in that cell.
- A baseline "matches" Targeted MPC where the interval of the difference includes zero, and "beats" or "trails" it only where the interval excludes zero.
- Ninety-plus intervals are unadjusted; the paper says so.
