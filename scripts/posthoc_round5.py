"""Post hoc round 5: common-settings ladder (W = 24, gamma = 0) and two real-data baselines on the T2 seeds.

Contract: acn/POSTHOC_ROUND5_PROTOCOL.md (approved by Varma 2026-11-28). Reuses the round-4 loaders, the
CE-LLF instance-identity check and the clustered bootstrap. Writes results/posthoc_round5/.

Run: uv run --offline python scripts/posthoc_round5.py [--workers 6] [--smoke]
"""
from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from papere.acn.analyse import load_rows_file
from papere.acn.instances import T2_MIN_PARTICIPANTS, build_t2_site_days
from papere.acn.load import DEFAULT_DATA_DIR, DEFAULT_SITES, load_all_sites
from papere.acn.pa import DEFAULT_PA_CSV, load_pa_sites
from papere.acn.run_t2 import protocol_sha256, run_t2
from papere.analysis import safe_ratio
from papere.posthoc_round3 import ClusteredBootstrap
from papere.posthoc_round4 import r4a_cells, verify_ce_llf_matches_registered

REPO = Path(__file__).resolve().parents[1]
PROTOCOL = REPO / "acn" / "POSTHOC_ROUND5_PROTOCOL.md"
OUT = REPO / "results" / "posthoc_round5"
REG = {"acn": REPO / "results/acn/registered_2026-11-26/t2_rows.jsonl",
       "pa": REPO / "results/acn/pa_registered_2026-11-26/t2_rows.jsonl"}
SEEDS = {"acn": (700_000, 700_199), "pa": (730_000, 730_199)}
NEW_POLICIES = ["mpc_ce_w24", "pop_mpc_g0", "guarded_mpc_e1_g0", "sllf", "mpc_ce_m1"]
LADDER = ["ce_llf", "mpc_ce_w24", "pop_mpc_g0", "guarded_mpc_e1_g0"]
BASELINES = ["sllf", "mpc_ce_m1"]
R, AMISS, MISS = "R_avoid_kwh_per100", "avoidable_deadline_misses_per100", "deadline_miss_count_per100"
BOOT_SEED = 790_500


def _amiss(row: dict) -> float:
    return float(row[AMISS]) if AMISS in row else float("nan")


def analyse(rows: list[dict], cell_ids: list[str], n_boot: int) -> dict:
    by = defaultdict(dict)
    for r in rows:
        if r.get("mode", "frozen") == "frozen":
            by[(r["cell_id"], r["policy"])][int(r["seed"])] = r
    bound = {(c, s): r for (c, p), d in by.items() if p == "bound" for s, r in d.items()}
    cb = ClusteredBootstrap(n_boot=n_boot, seed=BOOT_SEED)
    out = {}
    pols = LADDER + BASELINES
    for cid in cell_ids:
        seeds = sorted(set.intersection(*[set(by[(cid, p)]) for p in pols]))
        if not seeds:
            continue
        cl = [(str(by[(cid, "ce_llf")][s]["site"]), str(by[(cid, "ce_llf")][s]["date"])) for s in seeds]

        def vec(p, key):
            if key == "amiss":  # avoidable misses = misses minus the bound row's misses
                return np.array([float(by[(cid, p)][s][MISS]) - float(bound[(cid, s)][MISS]) for s in seeds])
            return np.array([float(by[(cid, p)][s][key]) for s in seeds])

        cell = {"n_seeds": len(seeds), "n_clusters": len(set(cl)), "means": {}, "steps": {}, "baselines": {}}
        for key, tag in ((R, "resid"), ("amiss", "amiss"), (MISS, "misses")):
            v = {p: vec(p, key) for p in pols}
            cell["means"][tag] = {p: float(v[p].mean()) for p in pols}
            steps = {"planning": ("ce_llf", "mpc_ce_w24"), "shared_hedging": ("mpc_ce_w24", "pop_mpc_g0"),
                     "targeting": ("pop_mpc_g0", "guarded_mpc_e1_g0")}
            for b in BASELINES:
                steps[f"{b}_minus_targeted"] = (b, "guarded_mpc_e1_g0")
                steps[f"ce_llf_minus_{b}"] = ("ce_llf", b)
            for name, (a, bb) in steps.items():
                st = cb.run({"d": v[a] - v[bb]}, {"m": lambda d: d["d"]}, clusters=cl)["m"]
                rec = {"value": st.value, "ci_lo": st.lo, "ci_hi": st.hi,
                       "excludes_zero": bool(st.lo > 0 or st.hi < 0)}
                (cell["steps"] if name in ("planning", "shared_hedging", "targeting") else cell["baselines"]
                 ).setdefault(tag, {})[name] = rec
            if tag == "resid":
                st = cb.run({"l": v["ce_llf"], "s": v["pop_mpc_g0"], "t": v["guarded_mpc_e1_g0"]},
                            {"share": lambda d: safe_ratio(d["l"] - d["s"], d["l"] - d["t"])}, clusters=cl)["share"]
                cell["shared_share"] = {"value": st.value, "ci_lo": st.lo, "ci_hi": st.hi}
        out[cid] = cell
    return out


def contrast(rows: list[dict], n_boot: int) -> dict:
    """Common-settings analogue of the registered secondary contrast: share(15) - share(60) at rho 1.15."""
    c15, c60 = "F0R_M3_dA1_db0_rho1.15_r0.3", "F0R_M3_dA4_db0_rho1.15_r0.3"
    by = defaultdict(dict)
    for r in rows:
        by[(r["cell_id"], r["policy"])][int(r["seed"])] = r
    pols = ("ce_llf", "pop_mpc_g0", "guarded_mpc_e1_g0")
    seeds = sorted(set.intersection(*[set(by[(c, p)]) for c in (c15, c60) for p in pols]))
    if not seeds:
        return {}
    cl = [(str(by[(c15, "ce_llf")][s]["site"]), str(by[(c15, "ce_llf")][s]["date"])) for s in seeds]
    v = {f"{c}_{p}": np.array([float(by[(cid, p)][s][R]) for s in seeds])
         for c, cid in (("a", c15), ("b", c60)) for p in pols}

    def sh(d, c):
        return safe_ratio(d[f"{c}_ce_llf"] - d[f"{c}_pop_mpc_g0"], d[f"{c}_ce_llf"] - d[f"{c}_guarded_mpc_e1_g0"])
    res = ClusteredBootstrap(n_boot=n_boot, seed=BOOT_SEED).run(
        v, {"share15": lambda d: sh(d, "a"), "share60": lambda d: sh(d, "b"),
            "drop": lambda d: sh(d, "a") - sh(d, "b")}, clusters=cl)
    return {k: {"value": x.value, "ci_lo": x.lo, "ci_hi": x.hi} for k, x in res.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--n-boot", type=int, default=10_000)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args()
    out = OUT / "smoke" if a.smoke else OUT
    out.mkdir(parents=True, exist_ok=True)
    cells = [c for _, c in r4a_cells()]
    cids = [c.cell_id for c in cells]
    result = {"meta": {"label": "post hoc round 5 (explanatory)", "protocol_sha256": protocol_sha256(PROTOCOL),
                       "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "policies": NEW_POLICIES, "n_boot": a.n_boot, "smoke": a.smoke}, "datasets": {}}
    for ds in ("acn", "pa"):
        t0 = time.perf_counter()
        if ds == "acn":
            sess, _ = load_all_sites(sites=DEFAULT_SITES, data_dir=DEFAULT_DATA_DIR, need_mode="requested")
        else:
            sess, _ = load_pa_sites(csv_path=DEFAULT_PA_CSV, delivery_mode="linear")
        days = build_t2_site_days(sess, min_participants=T2_MIN_PARTICIPANTS)
        reg = [r for r in load_rows_file(REG[ds]) if r["cell_id"] in set(cids)]
        lo, hi = SEEDS[ds]
        ver = verify_ce_llf_matches_registered(days, reg, seeds=list(range(lo, lo + 5)), cells=cells)
        seeds = list(range(lo, lo + 5)) if a.smoke else list(range(lo, hi + 1))
        rows_path = out / f"r5_{ds}_rows.jsonl"
        man = run_t2(days[:3] if a.smoke else days, seeds, rows_path, cells=cells, policies=NEW_POLICIES,
                     variant="t2", workers=a.workers, manifest_path=out / f"r5_{ds}_manifest.json",
                     protocol_path=PROTOCOL)
        new = load_rows_file(rows_path)
        keep = [r for r in reg if r["policy"] in ("ce_llf", "bound") and int(r["seed"]) in set(seeds)]
        rows = keep + [r for r in new if r["policy"] != "bound"]
        result["datasets"][ds] = {"verify": ver, "seconds": round(time.perf_counter() - t0, 1),
                                  "git": man.get("git"), "cells": analyse(rows, cids, a.n_boot),
                                  "secondary_contrast_common": contrast(rows, a.n_boot)}
        print(ds, "done", result["datasets"][ds]["seconds"], "s", flush=True)
    (out / "analysis.json").write_text(json.dumps(result, indent=1, default=str))
    print("wrote", out / "analysis.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
