"""Post hoc round 4 (R4a, R4b, R4c): cells, instance verification, and analysis.

Contract: ``acn/POSTHOC_ROUND4_PROTOCOL.md``.
- R4a: CE-MPC (``mpc_ce``) on the hash-locked T2 instances and seeds (ACN 700000-700199,
  Palo Alto 730000-730199) for reference (M=3, dA=2, rho=0.95) and tight (rho=1.15 at
  dA=1 and dA=4). Paired site-day clustered 95% intervals (10,000 resamples, seed 780500)
  for planning (CE-LLF - CE-MPC), shared hedging (CE-MPC - Shared-rate), and targeting
  (Shared-rate - Targeted) on residual and avoidable deadline misses.
- R4b: ``pop_mpc`` vs ``pop_mpc_g0`` (gamma = 0) on seeds 760000-760199 (real ACN and
  Palo Alto) on reference (dA=2, rho=0.95) and tight (dA=2, rho=1.15) cells. Guard on
  minus off plus joined Targeted (gamma = 0) minus Shared-rate (gamma = 0), paired and
  site-day clustered.
- R4c: Reconstruction-proxy sensitivity (ACN ``need_mode="delivered"``, Palo Alto
  ``delivery_mode="constant_power"``): T1 17:00 30-min exposure share, eligible T2
  site-day count, and T2 reference cell (CE-LLF, Shared-rate, Targeted) with clustered
  intervals reported beside registered values.
"""
from __future__ import annotations

from collections import defaultdict
import math
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

from papere.acn.analyse import H1_CELL_ID
from papere.acn.instances import T2SiteDayData, build_acn_instance, instance_feasibility, pick_site_day
from papere.analysis import AnalysisError, Stat, safe_ratio
from papere.instance import Cell
from papere.ledger import a_sha256, clair_for, evaluate
from papere.posthoc_round3 import (
    ClusteredBootstrap,
    DEFAULT_LEVEL,
    DEFAULT_N_BOOT,
    M6_REAL_SEEDS,
    MISS_KEY,
    R_AVOID_KEY,
    SMOKE_MAX_SITE_DAYS,
    SMOKE_SEEDS,
    _extract_clusters,
    _index_policy_rows,
    _stat_dict,
    m6_cells,
)
from papere.runner import (
    DEFAULT_FROZEN_PATH,
    DEFAULT_PARAMS_PATH,
    _Named,
    load_families,
    load_params,
)
from papere.sim import simulate

R4A_ACN_SEEDS: tuple[int, int] = (700_000, 700_199)
R4A_PA_SEEDS: tuple[int, int] = (730_000, 730_199)
R4A_POLICIES: tuple[str, ...] = ("mpc_ce",)
R4A_ALL_POLICIES: tuple[str, ...] = ("ce_llf", "mpc_ce", "pop_mpc", "guarded_mpc_e1")
R4A_BOOT_SEED = 780_500
R4A_VERIFY_N_SEEDS = 5

R4B_REAL_SEEDS: tuple[int, int] = M6_REAL_SEEDS  # (760_000, 760_199)
R4B_POLICIES: tuple[str, ...] = ("pop_mpc", "pop_mpc_g0")
R4B_BOOT_SEED = 781_500

R4C_ACN_SEEDS: tuple[int, int] = R4A_ACN_SEEDS
R4C_PA_SEEDS: tuple[int, int] = R4A_PA_SEEDS
R4C_T2_POLICIES: tuple[str, ...] = ("ce_llf", "pop_mpc", "guarded_mpc_e1")
R4C_BOOT_SEED = 782_500

_VERIFY_EXACT_FIELDS: tuple[str, ...] = (
    "site",
    "date",
    "N",
    "H",
    "A_sha256",
    "deadline_miss_count",
    "bound_short_count",
    "violation_count",
    "feasible_strict",
    "feasible_cap",
    "feasible_headroom",
)
_VERIFY_FLOAT_FIELDS: tuple[str, ...] = (
    "E_u",
    "D_u",
    "R_abs_u",
    "R_star_u",
    "R_avoid_u",
    "R_avoid_kwh_per100",
    "deadline_miss_count_per100",
    "violation_kwslot",
)


def r4a_cells() -> list[tuple[str, Cell]]:
    """Protocol R4a cells: reference (M=3, dA=2, rho=0.95) and tight (rho=1.15 at dA=1, dA=4)."""
    return [
        ("reference", Cell(family="F0R", M=3, delta_A=2, delta_b=0, rho=0.95, r=0.3)),
        ("tight15", Cell(family="F0R", M=3, delta_A=1, delta_b=0, rho=1.15, r=0.3)),
        ("tight60", Cell(family="F0R", M=3, delta_A=4, delta_b=0, rho=1.15, r=0.3)),
    ]


def r4b_cells() -> list[tuple[str, Cell]]:
    """Protocol R4b cells (same as round 3 M6): reference (dA=2, rho=0.95) and tight (dA=2, rho=1.15)."""
    return m6_cells()


def r4c_cells() -> list[tuple[str, Cell]]:
    """Protocol R4c T2 cell: reference (M=3, dA=2, rho=0.95)."""
    return [
        ("reference", Cell(family="F0R", M=3, delta_A=2, delta_b=0, rho=0.95, r=0.3)),
    ]


def _cell_label_r4a(cell_id: str) -> str:
    for lbl, cell in r4a_cells():
        if cell.cell_id == cell_id:
            return lbl
    return cell_id


def _cell_label_r4b(cell_id: str) -> str:
    for lbl, cell in r4b_cells():
        if cell.cell_id == cell_id:
            return lbl
    return cell_id


def _excludes_zero(st: Stat) -> bool | None:
    if not (math.isfinite(st.lo) and math.isfinite(st.hi)):
        return None
    return bool(st.lo > 0.0 or st.hi < 0.0)


def _step_stat_dict(st: Stat) -> dict[str, float | bool | None]:
    d: dict[str, float | bool | None] = dict(_stat_dict(st))
    d["excludes_zero"] = _excludes_zero(st)
    return d


def _credit_label(steps: Mapping[str, Stat]) -> str | None:
    """Protocol wording rule: credit steps whose paired CI excludes zero; else 'combined'."""
    defined = {k: _excludes_zero(v) for k, v in steps.items()}
    if any(v is None for v in defined.values()):
        return None
    credited = [k for k, ex in defined.items() if ex]
    return ",".join(credited) if credited else "combined"


def _bound_misses(
    by_cp: Mapping[tuple[str, str], Mapping[int, dict]],
    cell_id: str,
    ref_policy: str,
    seeds: Sequence[int],
) -> tuple[np.ndarray, str]:
    bound_rows = by_cp.get((cell_id, "bound"), {})
    if all(s in bound_rows and MISS_KEY in bound_rows[s] for s in seeds):
        return (
            np.array([float(bound_rows[s][MISS_KEY]) for s in seeds], dtype=np.float64),
            "bound_row_deadline_miss_count_per100",
        )
    if all(
        "bound_short_count" in by_cp[(cell_id, ref_policy)][s]
        and "N" in by_cp[(cell_id, ref_policy)][s]
        for s in seeds
    ):
        return (
            np.array(
                [
                    float(by_cp[(cell_id, ref_policy)][s]["bound_short_count"])
                    * 100.0
                    / float(by_cp[(cell_id, ref_policy)][s]["N"])
                    for s in seeds
                ],
                dtype=np.float64,
            ),
            "bound_short_count_per100",
        )
    return np.zeros(len(seeds), dtype=np.float64), "none_raw_deadline_miss_count_per100"


def _check_a_sha_match(
    by_cp: Mapping[tuple[str, str], Mapping[int, dict]],
    cell_id: str,
    policies: Sequence[str],
    seeds: Sequence[int],
) -> None:
    for s in seeds:
        ref_sha = by_cp[(cell_id, policies[0])][s].get("A_sha256")
        if ref_sha is None:
            continue
        for p in policies[1:]:
            other_sha = by_cp[(cell_id, p)][s].get("A_sha256")
            if other_sha is not None and other_sha != ref_sha:
                raise AnalysisError(
                    f"A_sha256 mismatch on ({cell_id}, seed={s}): "
                    f"{policies[0]} has {ref_sha}, {p} has {other_sha}"
                )


def verify_ce_llf_matches_registered(
    site_days: Sequence[T2SiteDayData],
    registered_rows: Sequence[dict],
    *,
    seeds: Sequence[int],
    cells: Sequence[Cell] | None = None,
    params_path: Path | str = DEFAULT_PARAMS_PATH,
    tol: float = 1e-12,
) -> dict:
    """Recompute ``ce_llf`` on ``seeds`` x ``cells`` and hard-fail on any difference from registered rows."""
    if not site_days:
        raise ValueError("site_days must be non-empty")
    seed_list = [int(s) for s in seeds]
    if not seed_list:
        raise ValueError("seeds must be non-empty")
    cell_list = [c for _, c in r4a_cells()] if cells is None else list(cells)
    if not cell_list:
        raise ValueError("cells must be non-empty")

    reg_by_cp, _ = _index_policy_rows(registered_rows, ("ce_llf",))
    params = load_params(params_path)
    fam_map = {f.name: f for f in load_families()}
    ce_fam = fam_map["ce_llf"]

    n_checked = 0
    for seed in seed_list:
        sd = pick_site_day(seed, site_days)
        for cell in cell_list:
            cid = cell.cell_id
            reg_row = reg_by_cp.get((cid, "ce_llf"), {}).get(seed)
            if reg_row is None:
                raise RuntimeError(
                    f"R4a verification failed: registered row missing for "
                    f"(cell_id={cid}, policy='ce_llf', seed={seed})"
                )
            inst = build_acn_instance(seed, cell, sd)
            feas = instance_feasibility(inst)
            A0 = inst.availability()
            sha0 = a_sha256(A0)
            clair0 = clair_for(inst, A0)
            pol = _Named(ce_fam.make(ce_fam.default, params), "ce_llf")
            traj = simulate(inst, cell, pol, seed)
            clair = clair0 if a_sha256(traj.A) == sha0 else None
            ev = evaluate(inst, traj, clair=clair)
            recomputed = {
                **ev,
                "site": sd.site,
                "date": sd.local_date.isoformat(),
                **feas,
            }

            diffs: list[str] = []
            for key in _VERIFY_EXACT_FIELDS:
                if key in reg_row and recomputed.get(key) != reg_row[key]:
                    diffs.append(f"{key}: got {recomputed.get(key)!r} != reg {reg_row[key]!r}")
            for key in _VERIFY_FLOAT_FIELDS:
                if key in reg_row:
                    got = float(recomputed[key])
                    exp = float(reg_row[key])
                    if not math.isclose(got, exp, rel_tol=0.0, abs_tol=tol):
                        diffs.append(f"{key}: got {got!r} != reg {exp!r} (diff={got - exp:.3e})")
            if diffs:
                raise RuntimeError(
                    f"R4a instance identity check failed on (cell_id={cid}, seed={seed}): "
                    + "; ".join(diffs)
                )
            n_checked += 1

    return {
        "passed": True,
        "n_seeds": len(seed_list),
        "seeds": seed_list,
        "cells": [c.cell_id for c in cell_list],
        "n_rows_checked": n_checked,
        "tol": float(tol),
    }


def analyse_r4a_rows(
    mpc_ce_rows: Sequence[dict],
    registered_rows: Sequence[dict],
    *,
    clustered: bool = True,
    n_boot: int = DEFAULT_N_BOOT,
    boot_seed: int = R4A_BOOT_SEED,
    level: float = DEFAULT_LEVEL,
    require_nonempty: bool = False,
) -> dict:
    """Analyse R4a step decomposition joining ``mpc_ce`` with registered ``ce_llf``, ``pop_mpc``, ``guarded_mpc_e1``.

    Gain convention (positive means the later step has lower residual / avoidable misses):
    - planning:       CE-LLF - CE-MPC
    - shared_hedging: CE-MPC - Shared-rate (pop_mpc)
    - targeting:      Shared-rate (pop_mpc) - Targeted (guarded_mpc_e1)
    - total_gain:     CE-LLF - Targeted
    """
    mpc_by_cp, mpc_cells = _index_policy_rows(mpc_ce_rows, ("mpc_ce", "bound"))
    reg_by_cp, reg_cells = _index_policy_rows(
        registered_rows, ("ce_llf", "pop_mpc", "guarded_mpc_e1", "bound")
    )

    # Merge into one lookup map: mpc_ce from new rows, comparators & bound from registered rows
    # (falling back to mpc_ce_rows bound only if registered bound is absent).
    by_cp: dict[tuple[str, str], dict[int, dict]] = defaultdict(dict)
    for (cid, pol), smap in reg_by_cp.items():
        by_cp[(cid, pol)].update(smap)
    for (cid, pol), smap in mpc_by_cp.items():
        if pol == "mpc_ce":
            by_cp[(cid, pol)].update(smap)
        elif pol == "bound" and (cid, "bound") not in by_cp:
            by_cp[(cid, pol)].update(smap)

    ordered_target_cids = [c.cell_id for _, c in r4a_cells()]
    all_cids = sorted(set(mpc_cells) | set(reg_cells))
    cell_ids = [c for c in ordered_target_cids if c in all_cids] + [
        c for c in all_cids if c not in ordered_target_cids
    ]

    boot = ClusteredBootstrap(n_boot=n_boot, seed=boot_seed, level=level)
    per_cell: dict[str, dict] = {}
    by_label: dict[str, dict] = {}

    for cid in cell_ids:
        seed_sets = [set(by_cp.get((cid, p), {}).keys()) for p in R4A_ALL_POLICIES]
        seeds = sorted(set.intersection(*seed_sets)) if seed_sets else []
        if not seeds:
            if require_nonempty and cid in ordered_target_cids:
                raise AnalysisError(
                    f"R4a analysis found 0 joined seeds for cell {cid!r} across {R4A_ALL_POLICIES}"
                )
            continue

        # Also check that bound matches cluster key if present in both.
        check_pols = list(R4A_ALL_POLICIES)
        if all(s in by_cp.get((cid, "bound"), {}) for s in seeds):
            check_pols.append("bound")
        clusters = _extract_clusters(by_cp, cid, check_pols, seeds) if clustered else None
        _check_a_sha_match(by_cp, cid, check_pols, seeds)

        r = {
            p: np.array([float(by_cp[(cid, p)][s][R_AVOID_KEY]) for s in seeds], dtype=np.float64)
            for p in R4A_ALL_POLICIES
        }
        m = {
            p: np.array([float(by_cp[(cid, p)][s][MISS_KEY]) for s in seeds], dtype=np.float64)
            for p in R4A_ALL_POLICIES
        }
        b_miss, bound_source = _bound_misses(by_cp, cid, "ce_llf", seeds)
        am = {p: m[p] - b_miss for p in R4A_ALL_POLICIES}

        res = boot.run(
            {
                "r_llf": r["ce_llf"],
                "r_ce": r["mpc_ce"],
                "r_pop": r["pop_mpc"],
                "r_targ": r["guarded_mpc_e1"],
                "r_plan": r["ce_llf"] - r["mpc_ce"],
                "r_hedge": r["mpc_ce"] - r["pop_mpc"],
                "r_target": r["pop_mpc"] - r["guarded_mpc_e1"],
                "r_total": r["ce_llf"] - r["guarded_mpc_e1"],
                "am_llf": am["ce_llf"],
                "am_ce": am["mpc_ce"],
                "am_pop": am["pop_mpc"],
                "am_targ": am["guarded_mpc_e1"],
                "am_plan": am["ce_llf"] - am["mpc_ce"],
                "am_hedge": am["mpc_ce"] - am["pop_mpc"],
                "am_target": am["pop_mpc"] - am["guarded_mpc_e1"],
                "am_total": am["ce_llf"] - am["guarded_mpc_e1"],
            },
            {
                k: (lambda d, _k=k: d[_k])
                for k in (
                    "r_llf", "r_ce", "r_pop", "r_targ",
                    "r_plan", "r_hedge", "r_target", "r_total",
                    "am_llf", "am_ce", "am_pop", "am_targ",
                    "am_plan", "am_hedge", "am_target", "am_total",
                )
            },
            clusters=clusters,
        )

        label = _cell_label_r4a(cid)
        r_steps = {
            "planning": res["r_plan"],
            "shared_hedging": res["r_hedge"],
            "targeting": res["r_target"],
        }
        am_steps = {
            "planning": res["am_plan"],
            "shared_hedging": res["am_hedge"],
            "targeting": res["am_target"],
        }
        entry = {
            "cell_id": cid,
            "cell_label": label,
            "n_seeds": len(seeds),
            "n_clusters": len(set(clusters)) if clusters is not None else None,
            "clustered": bool(clustered),
            "bound_miss_source": bound_source,
            "R_avoid_kwh_per100": {
                "means": {
                    "ce_llf": _stat_dict(res["r_llf"]),
                    "mpc_ce": _stat_dict(res["r_ce"]),
                    "pop_mpc": _stat_dict(res["r_pop"]),
                    "guarded_mpc_e1": _stat_dict(res["r_targ"]),
                },
                "steps": {
                    "planning": _step_stat_dict(res["r_plan"]),
                    "shared_hedging": _step_stat_dict(res["r_hedge"]),
                    "targeting": _step_stat_dict(res["r_target"]),
                },
                "total_gain": _step_stat_dict(res["r_total"]),
                "credit": _credit_label(r_steps),
            },
            "avoidable_deadline_misses_per100": {
                "means": {
                    "ce_llf": _stat_dict(res["am_llf"]),
                    "mpc_ce": _stat_dict(res["am_ce"]),
                    "pop_mpc": _stat_dict(res["am_pop"]),
                    "guarded_mpc_e1": _stat_dict(res["am_targ"]),
                },
                "steps": {
                    "planning": _step_stat_dict(res["am_plan"]),
                    "shared_hedging": _step_stat_dict(res["am_hedge"]),
                    "targeting": _step_stat_dict(res["am_target"]),
                },
                "total_gain": _step_stat_dict(res["am_total"]),
                "credit": _credit_label(am_steps),
            },
        }
        per_cell[cid] = entry
        if label in ("reference", "tight15", "tight60") and label not in by_label:
            by_label[label] = entry

    return {
        "study": "R4a_ce_mpc_decomposition",
        "meta": {
            "policies": list(R4A_ALL_POLICIES),
            "metric_residual": R_AVOID_KEY,
            "metric_misses": MISS_KEY,
            "gain_convention": "positive means later step is lower: planning=(ce_llf-mpc_ce), shared_hedging=(mpc_ce-pop_mpc), targeting=(pop_mpc-guarded_mpc_e1)",
            "clustered": bool(clustered),
            "cluster_unit": "site_day" if clustered else "seed",
            "n_boot": int(n_boot),
            "boot_seed": int(boot_seed),
            "level": float(level),
        },
        "cells": per_cell,
        "by_label": by_label,
    }


def analyse_r4b_rows(
    rows: Sequence[dict],
    *,
    m6_rows: Sequence[dict] | None = None,
    clustered: bool = True,
    n_boot: int = DEFAULT_N_BOOT,
    boot_seed: int = R4B_BOOT_SEED,
    level: float = DEFAULT_LEVEL,
    require_join: bool = False,
) -> dict:
    """Analyse R4b (``pop_mpc`` vs ``pop_mpc_g0``) and joined Targeted(g=0) minus Shared-rate(g=0).

    - Guard ablation contrast: ``pop_mpc - pop_mpc_g0`` (guard on minus guard off).
    - Joined gamma=0 contrast: ``guarded_mpc_e1_g0 - pop_mpc_g0`` (Targeted g=0 minus
      Shared-rate g=0), verifying identical cluster keys ``(site, date)`` across datasets.
    """
    by_cp, cell_ids = _index_policy_rows(rows, (*R4B_POLICIES, "bound"))
    m6_by_cp: dict[tuple[str, str], dict[int, dict]] = {}
    if m6_rows is not None:
        m6_by_cp, _ = _index_policy_rows(m6_rows, ("guarded_mpc_e1_g0", "bound"))

    boot = ClusteredBootstrap(n_boot=n_boot, seed=boot_seed, level=level)
    per_cell: dict[str, dict] = {}
    by_label: dict[str, dict] = {}

    for cid in cell_ids:
        seed_sets = [set(by_cp.get((cid, p), {}).keys()) for p in R4B_POLICIES]
        seeds = sorted(set.intersection(*seed_sets)) if seed_sets else []
        if not seeds:
            continue

        check_pols = list(R4B_POLICIES)
        if all(s in by_cp.get((cid, "bound"), {}) for s in seeds):
            check_pols.append("bound")
        clusters = _extract_clusters(by_cp, cid, check_pols, seeds) if clustered else None
        _check_a_sha_match(by_cp, cid, check_pols, seeds)

        r_on = np.array([float(by_cp[(cid, "pop_mpc")][s][R_AVOID_KEY]) for s in seeds], dtype=np.float64)
        r_off = np.array([float(by_cp[(cid, "pop_mpc_g0")][s][R_AVOID_KEY]) for s in seeds], dtype=np.float64)
        m_on = np.array([float(by_cp[(cid, "pop_mpc")][s][MISS_KEY]) for s in seeds], dtype=np.float64)
        m_off = np.array([float(by_cp[(cid, "pop_mpc_g0")][s][MISS_KEY]) for s in seeds], dtype=np.float64)
        b_miss, bound_source = _bound_misses(by_cp, cid, "pop_mpc", seeds)
        am_on = m_on - b_miss
        am_off = m_off - b_miss

        res = boot.run(
            {
                "r_on": r_on,
                "r_off": r_off,
                "r_diff": r_on - r_off,
                "m_on": m_on,
                "m_off": m_off,
                "m_diff": m_on - m_off,
                "am_on": am_on,
                "am_off": am_off,
                "am_diff": am_on - am_off,
            },
            {
                k: (lambda d, _k=k: d[_k])
                for k in (
                    "r_on", "r_off", "r_diff",
                    "m_on", "m_off", "m_diff",
                    "am_on", "am_off", "am_diff",
                )
            },
            clusters=clusters,
        )

        # Joined Targeted(g=0) minus Shared-rate(g=0)
        joined_out: dict | None = None
        if m6_rows is not None:
            j_by_cp: dict[tuple[str, str], dict[int, dict]] = {
                (cid, "pop_mpc_g0"): dict(by_cp.get((cid, "pop_mpc_g0"), {})),
                (cid, "guarded_mpc_e1_g0"): dict(m6_by_cp.get((cid, "guarded_mpc_e1_g0"), {})),
            }
            if (cid, "bound") in by_cp:
                j_by_cp[(cid, "bound")] = dict(by_cp[(cid, "bound")])
            elif (cid, "bound") in m6_by_cp:
                j_by_cp[(cid, "bound")] = dict(m6_by_cp[(cid, "bound")])

            j_seeds = sorted(
                set(j_by_cp[(cid, "pop_mpc_g0")].keys())
                & set(j_by_cp[(cid, "guarded_mpc_e1_g0")].keys())
            )
            if not j_seeds:
                if require_join:
                    raise AnalysisError(
                        f"R4b joined gamma=0 analysis found 0 overlapping seeds for cell {cid!r}"
                    )
                joined_out = {"joined": False, "n_seeds": 0}
            else:
                j_pols = ("guarded_mpc_e1_g0", "pop_mpc_g0")
                j_clusters = _extract_clusters(j_by_cp, cid, j_pols, j_seeds) if clustered else None
                _check_a_sha_match(j_by_cp, cid, j_pols, j_seeds)

                jr_t = np.array(
                    [float(j_by_cp[(cid, "guarded_mpc_e1_g0")][s][R_AVOID_KEY]) for s in j_seeds],
                    dtype=np.float64,
                )
                jr_s = np.array(
                    [float(j_by_cp[(cid, "pop_mpc_g0")][s][R_AVOID_KEY]) for s in j_seeds],
                    dtype=np.float64,
                )
                jm_t = np.array(
                    [float(j_by_cp[(cid, "guarded_mpc_e1_g0")][s][MISS_KEY]) for s in j_seeds],
                    dtype=np.float64,
                )
                jm_s = np.array(
                    [float(j_by_cp[(cid, "pop_mpc_g0")][s][MISS_KEY]) for s in j_seeds],
                    dtype=np.float64,
                )
                jb_miss, jb_src = _bound_misses(j_by_cp, cid, "pop_mpc_g0", j_seeds)
                jam_t = jm_t - jb_miss
                jam_s = jm_s - jb_miss

                jres = boot.run(
                    {
                        "r_t": jr_t,
                        "r_s": jr_s,
                        "r_diff": jr_t - jr_s,
                        "am_t": jam_t,
                        "am_s": jam_s,
                        "am_diff": jam_t - jam_s,
                        "m_t": jm_t,
                        "m_s": jm_s,
                        "m_diff": jm_t - jm_s,
                    },
                    {
                        k: (lambda d, _k=k: d[_k])
                        for k in (
                            "r_t", "r_s", "r_diff",
                            "am_t", "am_s", "am_diff",
                            "m_t", "m_s", "m_diff",
                        )
                    },
                    clusters=j_clusters,
                )
                joined_out = {
                    "joined": True,
                    "n_seeds": len(j_seeds),
                    "n_clusters": len(set(j_clusters)) if j_clusters is not None else None,
                    "bound_miss_source": jb_src,
                    "contrast": "targeted_g0_minus_shared_g0 (guarded_mpc_e1_g0 - pop_mpc_g0)",
                    "R_avoid_kwh_per100": {
                        "targeted_g0": _stat_dict(jres["r_t"]),
                        "shared_g0": _stat_dict(jres["r_s"]),
                        "targeted_g0_minus_shared_g0": _stat_dict(jres["r_diff"]),
                    },
                    "avoidable_deadline_misses_per100": {
                        "targeted_g0": _stat_dict(jres["am_t"]),
                        "shared_g0": _stat_dict(jres["am_s"]),
                        "targeted_g0_minus_shared_g0": _stat_dict(jres["am_diff"]),
                    },
                    "deadline_miss_count_per100": {
                        "targeted_g0": _stat_dict(jres["m_t"]),
                        "shared_g0": _stat_dict(jres["m_s"]),
                        "targeted_g0_minus_shared_g0": _stat_dict(jres["m_diff"]),
                    },
                }

        label = _cell_label_r4b(cid)
        entry = {
            "cell_id": cid,
            "cell_label": label,
            "n_seeds": len(seeds),
            "n_clusters": len(set(clusters)) if clusters is not None else None,
            "clustered": bool(clustered),
            "bound_miss_source": bound_source,
            "R_avoid_kwh_per100": {
                "guard_on": _stat_dict(res["r_on"]),
                "guard_off": _stat_dict(res["r_off"]),
                "guard_on_minus_guard_off": _stat_dict(res["r_diff"]),
            },
            "avoidable_deadline_misses_per100": {
                "guard_on": _stat_dict(res["am_on"]),
                "guard_off": _stat_dict(res["am_off"]),
                "guard_on_minus_guard_off": _stat_dict(res["am_diff"]),
            },
            "deadline_miss_count_per100": {
                "guard_on": _stat_dict(res["m_on"]),
                "guard_off": _stat_dict(res["m_off"]),
                "guard_on_minus_guard_off": _stat_dict(res["m_diff"]),
            },
        }
        if joined_out is not None:
            entry["targeted_g0_minus_shared_g0"] = joined_out
        per_cell[cid] = entry
        if label in ("reference", "tight") and label not in by_label:
            by_label[label] = entry

    return {
        "study": "R4b_shared_rate_guard_ablation",
        "meta": {
            "policies": list(R4B_POLICIES),
            "metric_residual": R_AVOID_KEY,
            "metric_misses": MISS_KEY,
            "contrast_guard": "guard_on_minus_guard_off (pop_mpc - pop_mpc_g0)",
            "contrast_g0": "targeted_g0_minus_shared_g0 (guarded_mpc_e1_g0 - pop_mpc_g0)",
            "clustered": bool(clustered),
            "cluster_unit": "site_day" if clustered else "seed",
            "n_boot": int(n_boot),
            "boot_seed": int(boot_seed),
            "level": float(level),
        },
        "cells": per_cell,
        "by_label": by_label,
    }


def analyse_r4c_t2_rows(
    rows: Sequence[dict],
    *,
    cell_id: str = H1_CELL_ID,
    clustered: bool = True,
    n_boot: int = DEFAULT_N_BOOT,
    boot_seed: int = R4C_BOOT_SEED,
    level: float = DEFAULT_LEVEL,
) -> dict:
    """Analyse R4c T2 reference-cell rows for CE-LLF, Shared-rate, and Targeted with clustered CIs."""
    by_cp, _ = _index_policy_rows(rows, (*R4C_T2_POLICIES, "bound"))
    seed_sets = [set(by_cp.get((cell_id, p), {}).keys()) for p in R4C_T2_POLICIES]
    seeds = sorted(set.intersection(*seed_sets)) if seed_sets else []
    if not seeds:
        raise AnalysisError(
            f"R4c T2 analysis found 0 complete seeds for cell {cell_id!r} across {R4C_T2_POLICIES}"
        )

    check_pols = list(R4C_T2_POLICIES)
    if all(s in by_cp.get((cell_id, "bound"), {}) for s in seeds):
        check_pols.append("bound")
    clusters = _extract_clusters(by_cp, cell_id, check_pols, seeds) if clustered else None
    _check_a_sha_match(by_cp, cell_id, check_pols, seeds)

    r = {
        p: np.array([float(by_cp[(cell_id, p)][s][R_AVOID_KEY]) for s in seeds], dtype=np.float64)
        for p in R4C_T2_POLICIES
    }
    m = {
        p: np.array([float(by_cp[(cell_id, p)][s][MISS_KEY]) for s in seeds], dtype=np.float64)
        for p in R4C_T2_POLICIES
    }
    b_miss, bound_source = _bound_misses(by_cp, cell_id, "ce_llf", seeds)
    am = {p: m[p] - b_miss for p in R4C_T2_POLICIES}

    boot = ClusteredBootstrap(n_boot=n_boot, seed=boot_seed, level=level)
    res = boot.run(
        {
            "r_ce": r["ce_llf"],
            "r_pop": r["pop_mpc"],
            "r_targ": r["guarded_mpc_e1"],
            "obl": r["ce_llf"] - r["pop_mpc"],
            "tot": r["ce_llf"] - r["guarded_mpc_e1"],
            "am_ce": am["ce_llf"],
            "am_pop": am["pop_mpc"],
            "am_targ": am["guarded_mpc_e1"],
            "m_ce": m["ce_llf"],
            "m_pop": m["pop_mpc"],
            "m_targ": m["guarded_mpc_e1"],
        },
        {
            "r_ce": lambda d: d["r_ce"],
            "r_pop": lambda d: d["r_pop"],
            "r_targ": lambda d: d["r_targ"],
            "oblivious_gain": lambda d: d["obl"],
            "total_gain": lambda d: d["tot"],
            "shared_rate_share": lambda d: safe_ratio(d["obl"], d["tot"]),
            "am_ce": lambda d: d["am_ce"],
            "am_pop": lambda d: d["am_pop"],
            "am_targ": lambda d: d["am_targ"],
            "m_ce": lambda d: d["m_ce"],
            "m_pop": lambda d: d["m_pop"],
            "m_targ": lambda d: d["m_targ"],
        },
        clusters=clusters,
    )

    return {
        "cell_id": cell_id,
        "n_seeds": len(seeds),
        "n_clusters": len(set(clusters)) if clusters is not None else None,
        "clustered": bool(clustered),
        "n_boot": int(n_boot),
        "boot_seed": int(boot_seed),
        "level": float(level),
        "bound_miss_source": bound_source,
        "R_avoid_kwh_per100": {
            "ce_llf": _stat_dict(res["r_ce"]),
            "pop_mpc": _stat_dict(res["r_pop"]),
            "guarded_mpc_e1": _stat_dict(res["r_targ"]),
            "oblivious_gain": _stat_dict(res["oblivious_gain"]),
            "total_gain": _stat_dict(res["total_gain"]),
        },
        "avoidable_deadline_misses_per100": {
            "ce_llf": _stat_dict(res["am_ce"]),
            "pop_mpc": _stat_dict(res["am_pop"]),
            "guarded_mpc_e1": _stat_dict(res["am_targ"]),
        },
        "deadline_miss_count_per100": {
            "ce_llf": _stat_dict(res["m_ce"]),
            "pop_mpc": _stat_dict(res["m_pop"]),
            "guarded_mpc_e1": _stat_dict(res["m_targ"]),
        },
        "shared_rate_share": _stat_dict(res["shared_rate_share"]),
    }


def _diff_opt(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    return float(a - b)


def build_r4c_comparison(
    *,
    dataset: str,
    variant_name: str,
    variant_t1: Mapping,
    variant_n_t2_site_days: int,
    variant_t2: Mapping,
    registered_t1: Mapping,
    registered_t2_analysis: Mapping,
    registered_n_t2_site_days: int | None = None,
    registered_t2_clustered: Mapping | None = None,
    extra: Mapping | None = None,
) -> dict:
    """Pair R4c variant outputs beside the hash-locked registered values."""
    vt1_30 = variant_t1["pooled"]["17:00"]["30"]
    rt1_30 = registered_t1["pooled"]["17:00"]["30"]
    rh1 = registered_t2_analysis["t2"]["h1"]

    t2_reg_summary = {
        "source": "registered t2_analysis.json (t2.h1)",
        "n_seeds": rh1.get("n_seeds"),
        "mean_ce_llf": rh1.get("mean_ce_llf"),
        "mean_pop_mpc": rh1.get("mean_pop_mpc"),
        "mean_guarded_mpc_e1": rh1.get("mean_guarded_mpc_e1"),
        "oblivious_gain": rh1.get("oblivious_gain"),
        "total_gain": rh1.get("total_gain"),
        "shared_rate_share": {
            "value": rh1.get("share"),
            "ci_lo": rh1["share_ci"][0] if rh1.get("share_ci") else None,
            "ci_hi": rh1["share_ci"][1] if rh1.get("share_ci") else None,
        },
    }

    change_vs_reg = {
        "t1_share_17_30": _diff_opt(vt1_30.get("share"), rt1_30.get("share")),
        "n_eligible_t2_site_days": (
            int(variant_n_t2_site_days) - int(registered_n_t2_site_days)
            if registered_n_t2_site_days is not None
            else None
        ),
        "R_avoid_kwh_per100": {
            "ce_llf": _diff_opt(
                variant_t2["R_avoid_kwh_per100"]["ce_llf"]["value"], rh1.get("mean_ce_llf")
            ),
            "pop_mpc": _diff_opt(
                variant_t2["R_avoid_kwh_per100"]["pop_mpc"]["value"], rh1.get("mean_pop_mpc")
            ),
            "guarded_mpc_e1": _diff_opt(
                variant_t2["R_avoid_kwh_per100"]["guarded_mpc_e1"]["value"],
                rh1.get("mean_guarded_mpc_e1"),
            ),
        },
        "shared_rate_share": _diff_opt(
            variant_t2["shared_rate_share"]["value"], rh1.get("share")
        ),
    }
    if registered_t2_clustered is not None:
        change_vs_reg["avoidable_deadline_misses_per100"] = {
            pol: _diff_opt(
                variant_t2["avoidable_deadline_misses_per100"][pol]["value"],
                registered_t2_clustered["avoidable_deadline_misses_per100"][pol]["value"],
            )
            for pol in R4C_T2_POLICIES
        }

    out: dict = {
        "dataset": dataset,
        "variant_name": variant_name,
        "t1_17_30": {
            "variant": {
                "share": vt1_30.get("share"),
                "share_ci": vt1_30.get("share_ci"),
                "energy_at_risk": vt1_30.get("energy_at_risk"),
                "energy_at_risk_ci": vt1_30.get("energy_at_risk_ci"),
                "n_site_days": vt1_30.get("n_site_days"),
                "n_pop_sessions": vt1_30.get("n_pop_sessions"),
                "n_regime_sessions": vt1_30.get("n_regime_sessions"),
            },
            "registered": {
                "share": rt1_30.get("share"),
                "share_ci": rt1_30.get("share_ci"),
                "energy_at_risk": rt1_30.get("energy_at_risk"),
                "energy_at_risk_ci": rt1_30.get("energy_at_risk_ci"),
                "n_site_days": rt1_30.get("n_site_days"),
                "n_pop_sessions": rt1_30.get("n_pop_sessions"),
                "n_regime_sessions": rt1_30.get("n_regime_sessions"),
            },
            "variant_minus_registered_share": _diff_opt(vt1_30.get("share"), rt1_30.get("share")),
        },
        "eligible_t2_site_days": {
            "variant": int(variant_n_t2_site_days),
            "registered": (
                int(registered_n_t2_site_days) if registered_n_t2_site_days is not None else None
            ),
            "variant_minus_registered": change_vs_reg["n_eligible_t2_site_days"],
        },
        "t2_reference": {
            "variant": dict(variant_t2),
            "registered_from_t2_analysis": t2_reg_summary,
            "registered_clustered": (
                dict(registered_t2_clustered) if registered_t2_clustered is not None else None
            ),
        },
        "change_vs_registered": change_vs_reg,
    }
    if extra:
        out["extra"] = dict(extra)
    return out
