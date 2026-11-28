"""Post hoc round 4, R4d: analysis of existing rows only (no simulation).

Contract: POSTHOC_ROUND4_PROTOCOL.md (paper-foundry, paper-e-segan/evidence), approved by
Varma 2026-11-28. Every number here is post hoc and explanatory.

Outputs results/posthoc_round4/r4d_rows.json in the paper_numbers schema
({"meta": ..., "numbers": {key: {value, ci_lo, ci_hi, unit, statistic, source_file}}}).

Run: uv run python scripts/posthoc_round4_rows.py
"""
from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
from collections import defaultdict
from pathlib import Path

import numpy as np

from papere.analysis import Bootstrap, safe_ratio
from papere.posthoc_round3 import ClusteredBootstrap

N_BOOT = 10_000
BOOT_SEED = 780_501
OUT = Path("results/posthoc_round4/r4d_rows.json")
LABEL = "post hoc round 4 (R4d, existing rows)"

T2_FILES = {
    "acn": Path("results/acn/registered_2026-11-26/t2_rows.jsonl"),
    "pa": Path("results/acn/pa_registered_2026-11-26/t2_rows.jsonl"),
}
M3_FILES = {"acn": Path("results/posthoc_round3/m3_acn_rows.jsonl"),
            "pa": Path("results/posthoc_round3/m3_pa_rows.jsonl")}
HELDOUT = Path("results/f0r_confirm/rows.jsonl")
E3 = Path("results/e3_conditioned.json")
FROZEN = Path("results/TUNING_FROZEN.json")

REF = "F0R_M3_dA2_db0_rho0.95_r0.3"
TIGHT15 = "F0R_M3_dA1_db0_rho1.15_r0.3"
TIGHT60 = "F0R_M3_dA4_db0_rho1.15_r0.3"
LLF, SHARED, TARGETED, BOUND = "ce_llf", "pop_mpc", "guarded_mpc_e1", "bound"
R, MISS = "R_avoid_kwh_per100", "deadline_miss_count_per100"
WH_PER_UNIT = 250.0

numbers: dict[str, dict] = {}


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def put(key, st=None, *, value=None, unit, statistic, source, n=None):
    if st is not None:
        rec = {"value": float(st.value), "ci_lo": float(st.lo), "ci_hi": float(st.hi)}
    else:
        rec = {"value": float(value), "ci_lo": None, "ci_hi": None}
    rec.update(unit=unit, statistic=statistic, source_file=str(source), label=LABEL)
    if n is not None:
        rec["n"] = n
    numbers[key] = rec


def read_rows(path: Path):
    op = gzip.open if path.suffix == ".gz" else open
    with op(path, "rt") as fh:
        for line in fh:
            yield json.loads(line)


def index(path: Path, cells, policies):
    by = defaultdict(dict)  # (cell, policy) -> seed -> row
    for r in read_rows(path):
        if r.get("mode", "frozen") != "frozen":
            continue
        if r["cell_id"] in cells and r["policy"] in policies:
            by[(r["cell_id"], r["policy"])][int(r["seed"])] = r
    return by


def common(by, cell, policies):
    s = set(by[(cell, policies[0])])
    for p in policies[1:]:
        s &= set(by[(cell, p)])
    return sorted(s)


def clusters_of(by, cell, pol, seeds):
    return [(str(by[(cell, pol)][s]["site"]), str(by[(cell, pol)][s]["date"])) for s in seeds]


def vec(by, cell, pol, key, seeds):
    return np.array([float(by[(cell, pol)][s][key]) for s in seeds])


def t2_block(site: str) -> None:
    path = T2_FILES[site]
    pols = (BOUND, LLF, SHARED, TARGETED)
    by = index(path, {REF, TIGHT15, TIGHT60}, pols)
    cb = ClusteredBootstrap(n_boot=N_BOOT, seed=BOOT_SEED)

    # S2: Oracle bound, need, residual over the recoverable part (reference cell)
    seeds = common(by, REF, pols)
    need = vec(by, REF, BOUND, "E_kwh_per100", seeds).mean()
    rstar = vec(by, REF, BOUND, "R_star_kwh_per100", seeds).mean()
    put(f"r4d/{site}/ref/need_kwh_per100", value=need, unit="kWh per 100",
        statistic="mean remaining need at 17:00", source=path, n=len(seeds))
    put(f"r4d/{site}/ref/oracle_rstar_kwh_per100", value=rstar, unit="kWh per 100",
        statistic="mean R* (Oracle bound residual)", source=path, n=len(seeds))
    put(f"r4d/{site}/ref/oracle_rstar_over_need", value=rstar / need, unit="ratio",
        statistic="mean R* / mean need", source=path)
    put(f"r4d/{site}/ref/oracle_misses_per100", value=vec(by, REF, BOUND, MISS, seeds).mean(),
        unit="per 100", statistic="Oracle bound deadline misses", source=path)
    for pol in (LLF, SHARED, TARGETED):
        ra = vec(by, REF, pol, R, seeds).mean()
        put(f"r4d/{site}/ref/{pol}/ravoid_over_recoverable", value=ra / (need - rstar),
            unit="ratio", statistic="mean R_avoid / (mean need - mean R*)", source=path)
        # D6: realized limit excess (kW-slots -> kWh at 0.25 h per slot), per event
        vk = vec(by, REF, pol, "violation_kwslot", seeds)
        put(f"r4d/{site}/ref/{pol}/limit_excess_kwh", value=0.25 * vk.mean(), unit="kWh per event",
            statistic="mean 0.25 * violation_kwslot", source=path)
        put(f"r4d/{site}/ref/{pol}/limit_excess_events_share",
            value=float((vec(by, REF, pol, "violation_count", seeds) > 0).mean()), unit="share",
            statistic="share of events with any slot over the limit", source=path)

    # D11: direct paired Shared - Targeted on the T2 seeds, clustered
    gaps = {}
    for tag, cell in (("ref", REF), ("tight15", TIGHT15), ("tight60", TIGHT60)):
        sd = common(by, cell, (SHARED, TARGETED))
        gaps[tag] = (sd, vec(by, cell, SHARED, R, sd) - vec(by, cell, TARGETED, R, sd))
        cl = clusters_of(by, cell, SHARED, sd)
        st = cb.run({"g": gaps[tag][1]}, {"m": lambda d: d["g"]}, clusters=cl)["m"]
        put(f"r4d/{site}/{tag}/shared_minus_targeted_ravoid", st, unit="kWh per 100",
            statistic="mean paired R_avoid(Shared) - R_avoid(Targeted), site-day clustered",
            source=path, n=len(sd))
    s15, g15 = gaps["tight15"]
    s60, g60 = gaps["tight60"]
    if s15 == s60:
        cl = clusters_of(by, TIGHT15, SHARED, s15)
        st = cb.run({"a": g60, "b": g15}, {"d": lambda d: d["a"] - d["b"]}, clusters=cl)["d"]
        put(f"r4d/{site}/tight/shared_minus_targeted_change_60_minus_15", st, unit="kWh per 100",
            statistic="paired change of the Shared - Targeted gap, 60 min minus 15 min, clustered",
            source=path, n=len(s15))


def replicate_share(site: str) -> None:
    path = M3_FILES[site]
    pols = (LLF, SHARED, TARGETED)
    rows = [r for r in read_rows(path) if r["policy"] in pols]
    # s = 0 reference cell: dA2, rho0.95, no redraw and no Beta-q
    cell = REF  # the s = 0 setting carries the plain cell id (redraw/betaq cells are suffixed)
    if not any(r["cell_id"] == cell for r in rows):
        raise SystemExit(f"{site}: s = 0 reference cell {cell} missing")
    by = index(path, {cell}, pols)
    sd = common(by, cell, pols)
    v = {p: vec(by, cell, p, R, sd) for p in pols}
    cb = ClusteredBootstrap(n_boot=N_BOOT, seed=BOOT_SEED)
    # The bootstrap passes cluster-weighted means (scalars for the point, arrays per resample).
    st = cb.run(v, {"share": lambda d: safe_ratio(d[LLF] - d[SHARED], d[LLF] - d[TARGETED])},
                clusters=clusters_of(by, cell, LLF, sd))["share"]
    put(f"r4d/{site}/replicate_s0/shared_share", st, unit="ratio",
        statistic=f"ratio of means (ce_llf - pop_mpc)/(ce_llf - guarded_mpc_e1), cell {cell}, clustered",
        source=path, n=len(sd))


def heldout_fixed_comparator() -> None:
    cells = {f"F0R_M3_dA{d}_db0_rho{rho}_r0.3" for d in (0, 1, 2, 4) for rho in ("0.95", "1.15")}
    by = index(HELDOUT, cells, (SHARED, TARGETED))
    bs = Bootstrap(n_boot=N_BOOT, seed=BOOT_SEED, level=0.95)
    for rho in ("0.95", "1.15"):
        cid = {d: f"F0R_M3_dA{d}_db0_rho{rho}_r0.3" for d in (0, 1, 2, 4)}
        sd = sorted(set.intersection(*[set(common(by, cid[d], (SHARED, TARGETED))) for d in cid]))
        g = {f"g{d}": vec(by, cid[d], SHARED, R, sd) - vec(by, cid[d], TARGETED, R, sd) for d in cid}
        st = bs.run(g, {"c": lambda x: 0.5 * (x["g2"] + x["g4"]) - 0.5 * (x["g0"] + x["g1"])})["c"]
        put(f"r4d/heldout/e1_fixed/M3_rho{rho}/contrast", st, unit="kWh per 100",
            statistic="held-out: mean gap over dA{2,4} minus mean gap over dA{0,1}, "
                      "gap = R_avoid(pop_mpc) - R_avoid(guarded_mpc_e1), unclustered 95%",
            source=HELDOUT, n=len(sd))
        for d in cid:
            put(f"r4d/heldout/e1_fixed/M3_rho{rho}/gap_dA{d}", value=g[f"g{d}"].mean(),
                unit="kWh per 100", statistic="held-out mean gap, Shared-rate comparator",
                source=HELDOUT, n=len(sd))


def prop_deviation() -> None:
    pts = json.load(open(E3))["points"]
    for check, tag in (("R_pop", "prop1"), ("gap_e1", "prop2"), ("gap_oracle", "prop1_gap_oracle")):
        dev = [abs(p["measured_minus_unconditional"]) for p in pts if p["check"] == check]
        put(f"r4d/{tag}/max_abs_dev_wh", value=WH_PER_UNIT * max(dev), unit="Wh",
            statistic=f"max |measured - closed form| over {len(dev)} '{check}' points, 1 unit = 250 Wh",
            source=E3, n=len(dev))


def tuned_table() -> dict:
    d = json.load(open(FROZEN))
    out = {}
    for pol in ("mpc_ce", "pop_mpc", "guarded_mpc_e1"):
        out[pol] = {cid: v["config"] for cid, v in sorted(d[pol].items())}
    return out


def main() -> None:
    for site in ("acn", "pa"):
        t2_block(site)
        replicate_share(site)
    heldout_fixed_comparator()
    prop_deviation()
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain", "src", "scripts"], text=True).strip())
    except Exception:
        commit, dirty = None, None
    inputs = [*T2_FILES.values(), *M3_FILES.values(), HELDOUT, E3, FROZEN]
    out = {"meta": {"label": LABEL, "git": {"commit": commit, "dirty": dirty},
                    "bootstrap": {"n_boot": N_BOOT, "seed": BOOT_SEED, "level": 0.95},
                    "inputs_sha256": {str(p): sha(p) for p in inputs}},
           "numbers": numbers, "tuned_settings": tuned_table()}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1))
    print(f"wrote {OUT}: {len(numbers)} numbers")


if __name__ == "__main__":
    main()
