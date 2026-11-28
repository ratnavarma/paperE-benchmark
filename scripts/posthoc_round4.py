"""Post hoc round 4 runner and analyser: R4a (CE-MPC), R4b (pop_mpc gamma=0), R4c (proxy sensitivity).

Contract: ``acn/POSTHOC_ROUND4_PROTOCOL.md``.
Writes rows, manifests, and ``analysis.json`` under ``results/posthoc_round4/`` (or a custom
``--out-dir``; in ``--smoke`` mode defaults to ``results/posthoc_round4/smoke/``, uses seeds
799990-799994, at most 3 site-days per dataset, and prints counts, timings, and projected
full-run times per block). Existing files such as ``results/posthoc_round4/r4d_rows.json``
are never modified.

Examples
--------
Smoke run (safe, fast; prints counts, timings, and projected full-run times):
  uv run python scripts/posthoc_round4.py --smoke --workers 4

Full protocol run (R4a + R4b + R4c):
  uv run python scripts/posthoc_round4.py --workers 6

R4a + R4b only (before running R4c):
  uv run python scripts/posthoc_round4.py --blocks r4a,r4b --workers 6
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from papere.acn.analyse import load_rows_file
from papere.acn.instances import T2_MIN_PARTICIPANTS, build_t2_site_days
from papere.acn.load import DEFAULT_DATA_DIR, DEFAULT_SITES, load_all_sites
from papere.acn.pa import (
    DEFAULT_PA_CSV,
    PA_T1_BOOT_SEED,
    load_pa_sites,
    summarize_pa_cleaning,
)
from papere.acn.run_t2 import protocol_sha256, run_t2
from papere.acn.t1 import T1_BOOT_SEED, evaluate_t1
from papere.posthoc_round3 import DEFAULT_N_BOOT, SMOKE_MAX_SITE_DAYS, SMOKE_SEEDS
from papere.posthoc_round4 import (
    R4A_ACN_SEEDS,
    R4A_BOOT_SEED,
    R4A_PA_SEEDS,
    R4A_POLICIES,
    R4A_VERIFY_N_SEEDS,
    R4B_BOOT_SEED,
    R4B_POLICIES,
    R4B_REAL_SEEDS,
    R4C_ACN_SEEDS,
    R4C_BOOT_SEED,
    R4C_PA_SEEDS,
    R4C_T2_POLICIES,
    analyse_r4a_rows,
    analyse_r4b_rows,
    analyse_r4c_t2_rows,
    build_r4c_comparison,
    r4a_cells,
    r4b_cells,
    r4c_cells,
    verify_ce_llf_matches_registered,
)
from papere.runner import (
    DEFAULT_FROZEN_PATH,
    DEFAULT_PARAMS_PATH,
    REPO_ROOT,
    _file_sha,
    _git,
    _write_json_atomic,
    parse_seeds,
)

DEFAULT_ROUND4_PROTOCOL = REPO_ROOT / "acn" / "POSTHOC_ROUND4_PROTOCOL.md"
DEFAULT_OUT_DIR = REPO_ROOT / "results" / "posthoc_round4"
DEFAULT_REG_ACN_DIR = REPO_ROOT / "results" / "acn" / "registered_2026-11-26"
DEFAULT_REG_PA_DIR = REPO_ROOT / "results" / "acn" / "pa_registered_2026-11-26"
DEFAULT_ROUND3_DIR = REPO_ROOT / "results" / "posthoc_round3"

ALL_BLOCKS: tuple[str, ...] = ("r4a", "r4b", "r4c")
ALL_DATASETS: tuple[str, ...] = ("acn", "pa")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run post hoc round 4 blocks R4a (CE-MPC), R4b (pop_mpc gamma=0), and R4c (proxy sensitivity)."
    )
    ap.add_argument(
        "--blocks",
        default="r4a,r4b,r4c",
        help="Comma-separated blocks from {r4a,r4b,r4c} (default: r4a,r4b,r4c)",
    )
    ap.add_argument(
        "--datasets",
        default="acn,pa",
        help="Comma-separated datasets from {acn,pa} (default: acn,pa)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory (default: results/posthoc_round4, or results/posthoc_round4/smoke with --smoke)",
    )
    ap.add_argument("--workers", type=int, default=1, help="Worker processes (default: 1)")
    ap.add_argument("--n-boot", type=int, default=DEFAULT_N_BOOT, help="Bootstrap resamples (default: 10000)")
    ap.add_argument("--acn-data-dir", type=Path, default=DEFAULT_DATA_DIR, help="ACN JSON.gz directory")
    ap.add_argument("--pa-csv", type=Path, default=DEFAULT_PA_CSV, help="Palo Alto CSV path")
    ap.add_argument("--registered-acn-dir", type=Path, default=DEFAULT_REG_ACN_DIR, help="Registered ACN results dir")
    ap.add_argument("--registered-pa-dir", type=Path, default=DEFAULT_REG_PA_DIR, help="Registered Palo Alto results dir")
    ap.add_argument("--round3-dir", type=Path, default=DEFAULT_ROUND3_DIR, help="Post hoc round 3 results dir")
    ap.add_argument(
        "--max-site-days",
        type=int,
        default=None,
        help="Optional cap on eligible T2 site-days per dataset (capped at 3 in --smoke)",
    )
    ap.add_argument("--r4a-acn-seeds", default=None, help="Override R4a ACN seed range A-B (default: 700000-700199)")
    ap.add_argument("--r4a-pa-seeds", default=None, help="Override R4a PA seed range A-B (default: 730000-730199)")
    ap.add_argument("--r4b-seeds", default=None, help="Override R4b seed range A-B (default: 760000-760199)")
    ap.add_argument("--r4c-acn-seeds", default=None, help="Override R4c ACN seed range A-B (default: 700000-700199)")
    ap.add_argument("--r4c-pa-seeds", default=None, help="Override R4c PA seed range A-B (default: 730000-730199)")
    ap.add_argument(
        "--smoke",
        action="store_true",
        help="Smoke mode: seeds 799990-799994, at most 3 site-days per dataset, print counts and timings",
    )
    return ap.parse_args(argv)


def _resolve_seed_pair(override: str | None, default_pair: tuple[int, int], smoke: bool) -> tuple[int, int]:
    if override is not None:
        return parse_seeds(override)
    return SMOKE_SEEDS if smoke else default_pair


def _count_seeds(pair: tuple[int, int]) -> int:
    return pair[1] - pair[0] + 1


def _seed_list(pair: tuple[int, int]) -> list[int]:
    return list(range(pair[0], pair[1] + 1))


def _load_registered_t2_rows(reg_dir: Path, cell_ids: set[str]) -> list[dict]:
    """Load only rows for ``cell_ids`` from ``<reg_dir>/t2_rows.jsonl``."""
    p = reg_dir / "t2_rows.jsonl"
    rows: list[dict] = []
    with p.open("rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.endswith("\n"):
                break
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r.get("cell_id") in cell_ids:
                rows.append(r)
    return rows


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    blocks = [b.strip().lower() for b in args.blocks.split(",") if b.strip()]
    bad_blocks = [b for b in blocks if b not in ALL_BLOCKS]
    if bad_blocks:
        raise SystemExit(f"unknown blocks {bad_blocks}; choose from {ALL_BLOCKS}")
    block_set = set(blocks)

    datasets = [d.strip().lower() for d in args.datasets.split(",") if d.strip()]
    bad_ds = [d for d in datasets if d not in ALL_DATASETS]
    if bad_ds:
        raise SystemExit(f"unknown datasets {bad_ds}; choose from {ALL_DATASETS}")
    ds_set = set(datasets)

    out_dir = args.out_dir
    if out_dir is None:
        out_dir = DEFAULT_OUT_DIR / "smoke" if args.smoke else DEFAULT_OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    max_sd = args.max_site_days
    if args.smoke:
        max_sd = SMOKE_MAX_SITE_DAYS if max_sd is None else min(int(max_sd), SMOKE_MAX_SITE_DAYS)

    seed_pairs = {
        "r4a": {
            "acn": _resolve_seed_pair(args.r4a_acn_seeds, R4A_ACN_SEEDS, args.smoke),
            "pa": _resolve_seed_pair(args.r4a_pa_seeds, R4A_PA_SEEDS, args.smoke),
        },
        "r4b": {
            "acn": _resolve_seed_pair(args.r4b_seeds, R4B_REAL_SEEDS, args.smoke),
            "pa": _resolve_seed_pair(args.r4b_seeds, R4B_REAL_SEEDS, args.smoke),
        },
        "r4c": {
            "acn": _resolve_seed_pair(args.r4c_acn_seeds, R4C_ACN_SEEDS, args.smoke),
            "pa": _resolve_seed_pair(args.r4c_pa_seeds, R4C_PA_SEEDS, args.smoke),
        },
    }
    reg_dirs = {"acn": args.registered_acn_dir, "pa": args.registered_pa_dir}

    r4a_cell_list = [c for _, c in r4a_cells()]
    r4b_cell_list = [c for _, c in r4b_cells()]
    r4c_cell_list = [c for _, c in r4c_cells()]

    timings: dict[str, float] = {}
    row_counts: dict[str, dict] = {}
    sd_counts: dict[str, dict] = {}
    verification: dict[str, dict] = {}

    # ------------------------------------------------------------------ Load baseline datasets (R4a / R4b)
    base_all_days: dict[str, list] = {}
    base_used_days: dict[str, list] = {}
    if block_set & {"r4a", "r4b"}:
        if "acn" in ds_set:
            t0 = time.perf_counter()
            acn_sess, _ = load_all_sites(sites=DEFAULT_SITES, data_dir=args.acn_data_dir, need_mode="requested")
            all_d = build_t2_site_days(acn_sess, min_participants=T2_MIN_PARTICIPANTS)
            kept = all_d[:max_sd] if max_sd is not None else all_d
            timings["acn_base_load_s"] = time.perf_counter() - t0
            base_all_days["acn"] = all_d
            base_used_days["acn"] = kept
            sd_counts["acn_base"] = {"total_eligible_site_days": len(all_d), "used_site_days": len(kept)}
        if "pa" in ds_set:
            t0 = time.perf_counter()
            pa_sess, _ = load_pa_sites(csv_path=args.pa_csv, delivery_mode="linear")
            all_d = build_t2_site_days(pa_sess, min_participants=T2_MIN_PARTICIPANTS)
            kept = all_d[:max_sd] if max_sd is not None else all_d
            timings["pa_base_load_s"] = time.perf_counter() - t0
            base_all_days["pa"] = all_d
            base_used_days["pa"] = kept
            sd_counts["pa_base"] = {"total_eligible_site_days": len(all_d), "used_site_days": len(kept)}

    # Cache registered T2 rows once per dataset when needed by R4a and/or R4c.
    reg_t2_rows_cache: dict[str, list[dict]] = {}
    if block_set & {"r4a", "r4c"}:
        needed_cids = set()
        if "r4a" in block_set:
            needed_cids.update(c.cell_id for c in r4a_cell_list)
        if "r4c" in block_set:
            needed_cids.update(c.cell_id for c in r4c_cell_list)
        for ds in datasets:
            t0 = time.perf_counter()
            reg_t2_rows_cache[ds] = _load_registered_t2_rows(reg_dirs[ds], needed_cids)
            timings[f"reg_{ds}_rows_load_s"] = time.perf_counter() - t0

    analysis_out: dict = {
        "meta": {
            "label": "post hoc round 4 (explanatory)",
            "smoke": bool(args.smoke),
            "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "protocol_path": str(DEFAULT_ROUND4_PROTOCOL),
            "protocol_sha256": protocol_sha256(DEFAULT_ROUND4_PROTOCOL),
            "population_params_sha256": _file_sha(DEFAULT_PARAMS_PATH),
            "tuning_frozen_sha256": _file_sha(DEFAULT_FROZEN_PATH),
            "git": _git(REPO_ROOT, [DEFAULT_PARAMS_PATH, DEFAULT_FROZEN_PATH]),
            "blocks": blocks,
            "datasets": datasets,
            "workers": int(args.workers),
            "n_boot": int(args.n_boot),
            "seeds": {b: {d: list(seed_pairs[b][d]) for d in datasets} for b in blocks},
            "site_day_counts": sd_counts,
        },
        "r4a": {},
        "r4b": {},
        "r4c": {},
    }

    # ------------------------------------------------------------------ R4a: CE-MPC on hash-locked T2 instances
    if "r4a" in block_set:
        reg_default_starts = {"acn": R4A_ACN_SEEDS[0], "pa": R4A_PA_SEEDS[0]}
        for ds in datasets:
            # Mandatory 5-seed CE-LLF identity check against registered rows (on full site-day pool).
            verify_seeds = list(range(reg_default_starts[ds], reg_default_starts[ds] + R4A_VERIFY_N_SEEDS))
            t0 = time.perf_counter()
            ver = verify_ce_llf_matches_registered(
                base_all_days[ds],
                reg_t2_rows_cache[ds],
                seeds=verify_seeds,
                cells=r4a_cell_list,
            )
            timings[f"r4a_{ds}_verify_s"] = time.perf_counter() - t0
            verification[ds] = ver

            pair = seed_pairs["r4a"][ds]
            seeds_list = _seed_list(pair)
            rows_path = out_dir / f"r4a_{ds}_rows.jsonl"
            manifest_path = out_dir / f"r4a_{ds}_manifest.json"
            t0 = time.perf_counter()
            man = run_t2(
                base_used_days[ds],
                seeds_list,
                rows_path,
                cells=r4a_cell_list,
                policies=R4A_POLICIES,
                variant="t2",
                workers=args.workers,
                manifest_path=manifest_path,
                protocol_path=DEFAULT_ROUND4_PROTOCOL,
            )
            timings[f"r4a_{ds}_s"] = time.perf_counter() - t0
            row_counts[f"r4a_{ds}"] = {
                "block": "r4a",
                "dataset": ds,
                "n_seeds": len(seeds_list),
                "n_cells": len(r4a_cell_list),
                "n_site_days": len(base_used_days[ds]),
                "rows_written": man["rows_written"],
                "rows_skipped": man["rows_skipped"],
                "total_rows": man["total_rows"],
            }

            mpc_rows = load_rows_file(rows_path)
            t0 = time.perf_counter()
            r4a_res = analyse_r4a_rows(
                mpc_rows,
                reg_t2_rows_cache[ds],
                clustered=True,
                n_boot=args.n_boot,
                boot_seed=R4A_BOOT_SEED,
                require_nonempty=not args.smoke,
            )
            r4a_res["ce_llf_verification"] = ver
            timings[f"r4a_{ds}_analyse_s"] = time.perf_counter() - t0
            analysis_out["r4a"][ds] = r4a_res

    # ------------------------------------------------------------------ R4b: pop_mpc vs pop_mpc_g0
    if "r4b" in block_set:
        for ds in datasets:
            pair = seed_pairs["r4b"][ds]
            seeds_list = _seed_list(pair)
            rows_path = out_dir / f"r4b_{ds}_rows.jsonl"
            manifest_path = out_dir / f"r4b_{ds}_manifest.json"
            t0 = time.perf_counter()
            man = run_t2(
                base_used_days[ds],
                seeds_list,
                rows_path,
                cells=r4b_cell_list,
                policies=R4B_POLICIES,
                variant="t2",
                workers=args.workers,
                manifest_path=manifest_path,
                protocol_path=DEFAULT_ROUND4_PROTOCOL,
            )
            timings[f"r4b_{ds}_s"] = time.perf_counter() - t0
            row_counts[f"r4b_{ds}"] = {
                "block": "r4b",
                "dataset": ds,
                "n_seeds": len(seeds_list),
                "n_cells": len(r4b_cell_list),
                "n_site_days": len(base_used_days[ds]),
                "rows_written": man["rows_written"],
                "rows_skipped": man["rows_skipped"],
                "total_rows": man["total_rows"],
            }

            r4b_rows = load_rows_file(rows_path)
            m6_path = args.round3_dir / f"m6_{ds}_rows.jsonl"
            m6_rows = load_rows_file(m6_path) if m6_path.exists() else None
            t0 = time.perf_counter()
            analysis_out["r4b"][ds] = analyse_r4b_rows(
                r4b_rows,
                m6_rows=m6_rows,
                clustered=True,
                n_boot=args.n_boot,
                boot_seed=R4B_BOOT_SEED,
                require_join=not args.smoke,
            )
            timings[f"r4b_{ds}_analyse_s"] = time.perf_counter() - t0

    # ------------------------------------------------------------------ R4c: reconstruction-proxy sensitivity
    if "r4c" in block_set:
        for ds in datasets:
            extra_info: dict = {}
            if ds == "acn":
                variant_name = "need_mode=delivered"
                t1_boot_seed = T1_BOOT_SEED
                t0 = time.perf_counter()
                var_sessions, _ = load_all_sites(
                    sites=DEFAULT_SITES,
                    data_dir=args.acn_data_dir,
                    need_mode="delivered",
                )
                timings["r4c_acn_load_s"] = time.perf_counter() - t0
            else:
                variant_name = "delivery_mode=constant_power"
                t1_boot_seed = PA_T1_BOOT_SEED
                t0 = time.perf_counter()
                var_sessions, pa_reports = load_pa_sites(
                    csv_path=args.pa_csv,
                    delivery_mode="constant_power",
                )
                timings["r4c_pa_load_s"] = time.perf_counter() - t0
                pooled_rep = summarize_pa_cleaning(pa_reports)
                extra_info = {
                    "constant_power_kw": 6.0,
                    "constant_power_linear_fallback_count_pooled": pooled_rep.constant_power_linear_fallback_count,
                    "kept_sessions_pooled": pooled_rep.kept_count,
                    "constant_power_linear_fallback_by_site": {
                        s: rep.constant_power_linear_fallback_count
                        for s, rep in sorted(pa_reports.items())
                        if rep.kept_count > 0
                    },
                }

            # T1 exposure share (same function as registered T1, with variant loader)
            t0 = time.perf_counter()
            var_t1 = evaluate_t1(
                var_sessions,
                event_hours=(17,),
                deltas_min=(30,),
                n_boot=args.n_boot,
                boot_seed=t1_boot_seed,
            )
            timings[f"r4c_{ds}_t1_s"] = time.perf_counter() - t0
            _write_json_atomic(out_dir / f"r4c_{ds}_t1.json", var_t1)

            # Eligible T2 site-days under variant
            var_all_days = build_t2_site_days(var_sessions, min_participants=T2_MIN_PARTICIPANTS)
            var_used_days = var_all_days[:max_sd] if max_sd is not None else var_all_days
            sd_counts[f"r4c_{ds}"] = {
                "total_eligible_site_days": len(var_all_days),
                "used_site_days": len(var_used_days),
            }

            pair = seed_pairs["r4c"][ds]
            seeds_list = _seed_list(pair)
            rows_path = out_dir / f"r4c_{ds}_rows.jsonl"
            manifest_path = out_dir / f"r4c_{ds}_manifest.json"
            t0 = time.perf_counter()
            man = run_t2(
                var_used_days,
                seeds_list,
                rows_path,
                cells=r4c_cell_list,
                policies=R4C_T2_POLICIES,
                variant="t2",
                workers=args.workers,
                manifest_path=manifest_path,
                protocol_path=DEFAULT_ROUND4_PROTOCOL,
            )
            timings[f"r4c_{ds}_s"] = time.perf_counter() - t0
            row_counts[f"r4c_{ds}"] = {
                "block": "r4c",
                "dataset": ds,
                "n_seeds": len(seeds_list),
                "n_cells": len(r4c_cell_list),
                "n_site_days": len(var_used_days),
                "total_eligible_t2_site_days": len(var_all_days),
                "rows_written": man["rows_written"],
                "rows_skipped": man["rows_skipped"],
                "total_rows": man["total_rows"],
            }

            var_rows = load_rows_file(rows_path)
            reg_t1 = json.loads((reg_dirs[ds] / "t1.json").read_text())
            reg_t2_an = json.loads((reg_dirs[ds] / "t2_analysis.json").read_text())
            reg_sum_path = reg_dirs[ds] / "summary.json"
            reg_n_sd = (
                int(json.loads(reg_sum_path.read_text())["n_t2_site_days"])
                if reg_sum_path.exists()
                else None
            )

            t0 = time.perf_counter()
            var_t2_an = analyse_r4c_t2_rows(
                var_rows,
                clustered=True,
                n_boot=args.n_boot,
                boot_seed=R4C_BOOT_SEED,
            )
            reg_t2_clustered = analyse_r4c_t2_rows(
                reg_t2_rows_cache[ds],
                clustered=True,
                n_boot=args.n_boot,
                boot_seed=R4C_BOOT_SEED,
            )
            analysis_out["r4c"][ds] = build_r4c_comparison(
                dataset=ds,
                variant_name=variant_name,
                variant_t1=var_t1,
                variant_n_t2_site_days=len(var_all_days),
                variant_t2=var_t2_an,
                registered_t1=reg_t1,
                registered_t2_analysis=reg_t2_an,
                registered_n_t2_site_days=reg_n_sd,
                registered_t2_clustered=reg_t2_clustered,
                extra=extra_info or None,
            )
            timings[f"r4c_{ds}_analyse_s"] = time.perf_counter() - t0

    # ------------------------------------------------------------------ Projected full-run times per block
    full_seed_targets = {
        "r4a_acn": _count_seeds(R4A_ACN_SEEDS),
        "r4a_pa": _count_seeds(R4A_PA_SEEDS),
        "r4b_acn": _count_seeds(R4B_REAL_SEEDS),
        "r4b_pa": _count_seeds(R4B_REAL_SEEDS),
        "r4c_acn": _count_seeds(R4C_ACN_SEEDS),
        "r4c_pa": _count_seeds(R4C_PA_SEEDS),
    }
    projected_components: dict[str, float] = {}
    projected_by_block: dict[str, float] = {b: 0.0 for b in blocks}
    shared_load_s = sum(
        v
        for k, v in timings.items()
        if k.endswith("_base_load_s") or k.endswith("_rows_load_s")
    )
    proj_total = shared_load_s

    for key, rc in row_counts.items():
        block = rc["block"]
        sim_s = timings.get(f"{key}_s", 0.0)
        an_s = timings.get(f"{key}_analyse_s", 0.0)
        ver_s = timings.get(f"{key}_verify_s", 0.0)
        t1_s = timings.get(f"{key}_t1_s", 0.0)
        var_load_s = timings.get(f"{key}_load_s", 0.0)
        n_ran = max(1, int(rc["n_seeds"]))
        n_full = full_seed_targets[key]
        proj_sim = sim_s * (n_full / n_ran)
        comp_total = proj_sim + an_s + ver_s + t1_s + var_load_s
        projected_components[f"{key}_sim_s"] = round(proj_sim, 2)
        projected_components[f"{key}_total_s"] = round(comp_total, 2)
        projected_by_block[block] += comp_total
        proj_total += comp_total

    _write_json_atomic(out_dir / "analysis.json", analysis_out)

    summary = {
        "smoke": bool(args.smoke),
        "blocks": blocks,
        "datasets": datasets,
        "workers": int(args.workers),
        "out_dir": str(out_dir),
        "site_day_counts": sd_counts,
        "ce_llf_verification": verification,
        "row_counts": row_counts,
        "timings_s": {k: round(v, 3) for k, v in timings.items()},
        "total_wall_s": round(sum(timings.values()), 3),
        "projected_full_run_s": {
            "at_workers": int(args.workers),
            "shared_load_s": round(shared_load_s, 2),
            "by_block_s": {b: round(v, 2) for b, v in projected_by_block.items()},
            "by_block_min": {b: round(v / 60.0, 2) for b, v in projected_by_block.items()},
            "components": projected_components,
            "total_s": round(proj_total, 2),
            "total_min": round(proj_total / 60.0, 2),
        },
    }
    _write_json_atomic(out_dir / "summary.json", summary)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
