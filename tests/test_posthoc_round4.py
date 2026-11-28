"""Tests for post hoc round 4 (R4a, R4b, R4c).

Every simulation test uses tuning seeds 60000-60049 only, complying with
``tests/test_seed_rule.py``.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from papere.acn.analyse import H1_CELL_ID, load_rows_file
from papere.acn.instances import T2SiteDayData, build_t2_site_days
from papere.acn.load import (
    clean_session,
    clean_sessions,
    extract_need,
)
from papere.acn.pa import (
    PA_CONSTANT_POWER_KW,
    PA_TIMEZONE,
    clean_pa_rows,
    summarize_pa_cleaning,
)
from papere.acn.run_t2 import run_t2
from papere.acn.t1 import evaluate_t1
from papere.analysis import AnalysisError
from papere.generator import generate_f0r
from papere.instance import Cell
from papere.ledger import evaluate
from papere.policies.base import PopulationParams
from papere.policies.catalog import ABLATION_BY_NAME, FAMILIES
from papere.posthoc_round4 import (
    R4A_BOOT_SEED,
    R4B_BOOT_SEED,
    R4C_BOOT_SEED,
    analyse_r4a_rows,
    analyse_r4b_rows,
    analyse_r4c_t2_rows,
    build_r4c_comparison,
    r4a_cells,
    r4b_cells,
    verify_ce_llf_matches_registered,
)
from papere.sim import simulate

ROOT = Path(__file__).resolve().parents[1]
PARAMS = PopulationParams(
    **json.loads((ROOT / "results" / "population_params.json").read_text())["values"]
)
FROZEN = json.loads((ROOT / "results" / "TUNING_FROZEN.json").read_text())
FAM = {f.name: f for f in FAMILIES}
LA = ZoneInfo(PA_TIMEZONE)

CELL_REF = Cell(family="F0R", M=3, delta_A=2, delta_b=0, rho=0.95, r=0.3)
CELL_TIGHT_R4B = Cell(family="F0R", M=3, delta_A=2, delta_b=0, rho=1.15, r=0.3)


def _rfc2822_utc(dt_local: datetime) -> str:
    return dt_local.astimezone(ZoneInfo("UTC")).strftime("%a, %d %b %Y %H:%M:%S GMT")


def _make_raw_acn_session(
    *,
    conn_local: datetime,
    duration_min: float = 120.0,
    kwh_delivered: float = 9.0,
    current_pts: list[tuple[float, float]] | None = None,
    user_inputs: list[dict] | None = None,
    session_id: str = "s1",
) -> dict:
    disc_local = conn_local + timedelta(minutes=duration_min)
    if current_pts is None:
        current_pts = [(0.0, 20.0), (duration_min / 2.0, 10.0)]
    return {
        "sessionID": session_id,
        "userID": "u1",
        "timezone": PA_TIMEZONE,
        "connectionTime": _rfc2822_utc(conn_local),
        "disconnectTime": _rfc2822_utc(disc_local),
        "kWhDelivered": kwh_delivered,
        "userInputs": user_inputs,
        "pilotSignal": {
            "timestamps": [_rfc2822_utc(conn_local)],
            "pilot": [32.0],
        },
        "chargingCurrent": {
            "timestamps": [
                _rfc2822_utc(conn_local + timedelta(minutes=m)) for m, _ in current_pts
            ],
            "current": [v for _, v in current_pts],
        },
    }


def _pa_row(
    *,
    start_date: str = "11/4/2019 15:00",
    end_date: str = "11/4/2019 19:00",
    energy_kwh: str = "12.0",
    station: str = "PALO ALTO CA / HAMILTON #1",
    address: str = "250 Hamilton Ave",
    event_id: str = "1001",
) -> dict[str, str]:
    return {
        "Station Name": station,
        "MAC Address": "000D:6F00:015A:9D76",
        "Org Name": "City of Palo Alto",
        "Start Date": start_date,
        "Start Time Zone": "PST",
        "End Date": end_date,
        "End Time Zone": "PST",
        "Transaction Date (Pacific Time)": end_date,
        "Total Duration (hh:mm:ss)": "4:00:00",
        "Charging Time (hh:mm:ss)": "2:00:00",
        "Energy (kWh)": energy_kwh,
        "Port Type": "Level 2",
        "Port Number": "1",
        "Address 1": address,
        "Plug In Event Id": event_id,
        "User ID": "5001",
    }


def _dummy_site_day(n: int = 10, site: str = "caltech", day: int = 4) -> T2SiteDayData:
    return T2SiteDayData(
        site=site,
        local_date=date(2019, 11, day),
        timezone=PA_TIMEZONE,
        n_cleaned_sessions=20,
        session_ids=tuple(f"s{i}" for i in range(n)),
        E=np.array([4 + (i % 7) for i in range(n)], dtype=np.int64),
        P=np.full(n, 6, dtype=np.int64),
        a=np.zeros(n, dtype=np.int64),
        d=np.array([2 + (i % 10) for i in range(n)], dtype=np.int64),
    )


# ------------------------------------------------------------------ 1. pop_mpc_g0 & mpc_ce
@pytest.mark.parametrize("cell", [CELL_REF, CELL_TIGHT_R4B], ids=lambda c: c.cell_id)
def test_pop_mpc_g0_equals_pop_mpc_with_gamma0(cell):
    assert len(FAMILIES) == 17  # base spec catalog untouched
    assert "pop_mpc_g0" in ABLATION_BY_NAME
    g0_fam = ABLATION_BY_NAME["pop_mpc_g0"]
    assert g0_fam.kind == "oblivious"
    assert g0_fam.tuned_from == "pop_mpc"
    assert not g0_fam.tunable

    frozen_cfg = dict(FROZEN["pop_mpc"][cell.cell_id]["config"])
    assert frozen_cfg["gamma"] > 0.0  # ablation is active on both R4b cells
    direct_g0_cfg = {**frozen_cfg, "gamma": 0.0}

    for seed in range(60000, 60006):
        inst = generate_f0r(seed, cell)
        pol_g0 = g0_fam.make(frozen_cfg, PARAMS)
        pol_direct = FAM["pop_mpc"].make(direct_g0_cfg, PARAMS)
        assert pol_g0.gamma == 0.0
        assert (pol_g0.W, pol_g0.m, pol_g0.k) == (frozen_cfg["W"], float(frozen_cfg["m"]), 0)

        tr_g0 = simulate(inst, cell, pol_g0, seed)
        tr_dir = simulate(inst, cell, pol_direct, seed)
        assert np.array_equal(tr_g0.x, tr_dir.x)
        assert np.array_equal(tr_g0.y, tr_dir.y)
        assert np.array_equal(tr_g0.r_final, tr_dir.r_final)
        assert np.array_equal(tr_g0.A, tr_dir.A)
        assert np.array_equal(tr_g0.rounds, tr_dir.rounds)

        ev_g0 = evaluate(inst, tr_g0)
        ev_dir = evaluate(inst, tr_dir)
        assert ev_g0["R_avoid_kwh_per100"] == pytest.approx(ev_dir["R_avoid_kwh_per100"])
        assert ev_g0["deadline_miss_count_per100"] == pytest.approx(
            ev_dir["deadline_miss_count_per100"]
        )


def test_run_t2_accepts_mpc_ce_and_pop_mpc_g0(tmp_path: Path):
    sds = [_dummy_site_day(n=8, site="caltech", day=4), _dummy_site_day(n=9, site="jpl", day=5)]

    # R4a: mpc_ce on all 3 R4a cells
    p_r4a = tmp_path / "r4a.jsonl"
    man_a = run_t2(
        sds,
        [60000, 60001],
        p_r4a,
        cells=[c for _, c in r4a_cells()],
        policies=("mpc_ce",),
        workers=1,
    )
    assert man_a["status"] == "complete"
    assert man_a["rows_written"] == 2 * 3 * 2  # 2 seeds x 3 cells x (bound + mpc_ce)
    rows_a = load_rows_file(p_r4a)
    assert {r["policy"] for r in rows_a} == {"bound", "mpc_ce"}
    for r in rows_a:
        if r["policy"] == "mpc_ce":
            assert r["config"] == FROZEN["mpc_ce"][r["cell_id"]]["config"]

    # R4b: pop_mpc and pop_mpc_g0 on both R4b cells
    p_r4b = tmp_path / "r4b.jsonl"
    man_b = run_t2(
        sds,
        [60000, 60001],
        p_r4b,
        cells=[c for _, c in r4b_cells()],
        policies=("pop_mpc", "pop_mpc_g0"),
        workers=1,
    )
    assert man_b["status"] == "complete"
    assert man_b["rows_written"] == 2 * 2 * 3  # 2 seeds x 2 cells x (bound + 2 policies)
    rows_b = load_rows_file(p_r4b)
    assert {r["policy"] for r in rows_b} == {"bound", "pop_mpc", "pop_mpc_g0"}


# ------------------------------------------------------------------ 2. ACN need_mode
def test_acn_default_need_mode_and_delivered_mode():
    base = datetime(2019, 11, 4, 16, 0, tzinfo=LA)
    raws = [
        _make_raw_acn_session(
            conn_local=base,
            duration_min=120.0,
            kwh_delivered=9.0,
            current_pts=[(0.0, 20.0), (60.0, 10.0)],
            user_inputs=[{"kWhRequested": 18.0}],
            session_id="req_session",
        ),
        _make_raw_acn_session(
            conn_local=base,
            duration_min=90.0,
            kwh_delivered=6.5,
            current_pts=[(0.0, 16.0)],
            user_inputs=None,
            session_id="noreq_session",
        ),
    ]

    # Default reproduces explicit need_mode="requested" identically
    s_def, rep_def = clean_sessions(raws, site="caltech")
    s_req, rep_req = clean_sessions(raws, site="caltech", need_mode="requested")
    assert rep_def == rep_req
    assert len(s_def) == len(s_req) == 2
    for a, b in zip(s_def, s_req):
        assert a.session_id == b.session_id
        assert a.need_kwh == b.need_kwh
        assert a.need_source == b.need_source
        assert a.kwh_delivered == b.kwh_delivered
        assert np.array_equal(a.current_1m, b.current_1m)
        assert np.array_equal(a._cum_area, b._cum_area)
        assert a.delivery_power_kw is None and b.delivery_power_kw is None

    assert extract_need(raws[0], 9.0) == (18.0, "requested")
    assert extract_need(raws[0], 9.0, need_mode="delivered") == (9.0, "delivered")

    # need_mode="delivered" sets need == kWhDelivered and leaves delivered curve unchanged
    s_del, rep_del = clean_sessions(raws, site="caltech", need_mode="delivered")
    assert rep_del == rep_def
    for orig, var in zip(s_def, s_del):
        assert var.need_kwh == pytest.approx(var.kwh_delivered)
        assert var.need_source == "delivered"
        assert np.array_equal(var.current_1m, orig.current_1m)
        assert np.array_equal(var._cum_area, orig._cum_area)
        t_mid = orig.connection_ts + 3600.0
        assert var.delivered_energy_at(t_mid) == pytest.approx(orig.delivered_energy_at(t_mid))
        assert var.remaining_need_at(t_mid) == pytest.approx(
            var.kwh_delivered - orig.delivered_energy_at(t_mid)
        )
    # First session had requested 18.0 vs delivered 9.0 (2:1 current -> 6.0 kWh in first hour)
    t_1h = s_del[0].connection_ts + 3600.0
    assert s_def[0].delivered_energy_at(t_1h) == pytest.approx(6.0)
    assert s_def[0].remaining_need_at(t_1h) == pytest.approx(12.0)
    assert s_del[0].delivered_energy_at(t_1h) == pytest.approx(6.0)
    assert s_del[0].remaining_need_at(t_1h) == pytest.approx(3.0)

    with pytest.raises(ValueError):
        extract_need(raws[0], 9.0, need_mode="bogus")
    with pytest.raises(ValueError):
        clean_session(raws[0], site="caltech", need_mode="bogus")


# ------------------------------------------------------------------ 3. Palo Alto delivery_mode
def test_pa_default_delivery_mode_and_constant_power_behavior():
    rows = [
        # Long stay: 4 h, 12 kWh -> E/6 = 2 h (met at 17:00, idle 17:00-19:00)
        _pa_row(start_date="11/4/2019 15:00", end_date="11/4/2019 19:00", energy_kwh="12.0", event_id="long"),
        # Exact rate: 2 h, 12 kWh -> E/6 = 2 h (met exactly at unplug 17:00)
        _pa_row(start_date="11/4/2019 15:00", end_date="11/4/2019 17:00", energy_kwh="12.0", event_id="exact"),
        # Too short for 6 kW: 1 h, 12 kWh (needs 12 kW > 6 kW -> linear fallback, counted!)
        _pa_row(start_date="11/4/2019 15:00", end_date="11/4/2019 16:00", energy_kwh="12.0", event_id="short"),
    ]

    # Default reproduces delivery_mode="linear" identically
    by_def, rep_def = clean_pa_rows(rows)
    by_lin, rep_lin = clean_pa_rows(rows, delivery_mode="linear")
    assert rep_def == rep_lin
    assert summarize_pa_cleaning(rep_def).constant_power_linear_fallback_count == 0
    for a, b in zip(by_def["250 Hamilton Ave"], by_lin["250 Hamilton Ave"]):
        assert a.session_id == b.session_id
        assert a.delivery_power_kw is None and b.delivery_power_kw is None
        t_mid = 0.5 * (a.connection_ts + a.disconnect_ts)
        assert a.delivered_energy_at(t_mid) == pytest.approx(b.delivered_energy_at(t_mid))

    # Constant power mode
    by_cp, rep_cp = clean_pa_rows(rows, delivery_mode="constant_power")
    pooled = summarize_pa_cleaning(rep_cp)
    assert pooled.kept_count == 3
    assert pooled.constant_power_linear_fallback_count == 1  # only "short" falls back

    by_id = {s.session_id.split(":")[-1]: s for s in by_cp["250 Hamilton Ave"]}

    # Long stay: min(plug-in + E/6 h, unplug) = plug-in + 2 h
    s_long = by_id["long"]
    assert s_long.delivery_power_kw == pytest.approx(PA_CONSTANT_POWER_KW)
    t0 = s_long.connection_ts
    t_done = min(t0 + (s_long.kwh_delivered / 6.0) * 3600.0, s_long.disconnect_ts)
    assert t_done == pytest.approx(t0 + 2.0 * 3600.0)
    assert s_long.delivered_energy_at(t0) == pytest.approx(0.0)
    assert s_long.delivered_energy_at(t0 + 1800.0) == pytest.approx(3.0)  # 0.5 h * 6 kW
    assert s_long.delivered_energy_at(t0 + 3600.0) == pytest.approx(6.0)  # 1.0 h * 6 kW
    assert s_long.delivered_energy_at(t_done) == pytest.approx(12.0)      # exact at E/6 h
    assert s_long.remaining_need_at(t_done) == pytest.approx(0.0)
    assert s_long.delivered_energy_at(t0 + 3.0 * 3600.0) == pytest.approx(12.0)  # idle
    assert s_long.remaining_need_at(t0 + 3.0 * 3600.0) == pytest.approx(0.0)

    # Exact-rate stay: meets E at unplug without fallback
    s_exact = by_id["exact"]
    assert s_exact.delivery_power_kw == pytest.approx(PA_CONSTANT_POWER_KW)
    assert s_exact.delivered_energy_at(s_exact.connection_ts + 3600.0) == pytest.approx(6.0)
    assert s_exact.delivered_energy_at(s_exact.disconnect_ts) == pytest.approx(12.0)

    # Too-short stay: falls back to linear, reaches E exactly at unplug = min(plug-in + E/6, unplug)
    s_short = by_id["short"]
    assert s_short.delivery_power_kw is None
    t_done_short = min(s_short.connection_ts + (s_short.kwh_delivered / 6.0) * 3600.0, s_short.disconnect_ts)
    assert t_done_short == pytest.approx(s_short.disconnect_ts)
    assert s_short.delivered_energy_at(s_short.connection_ts + 1800.0) == pytest.approx(6.0)  # linear 12 kW
    assert s_short.delivered_energy_at(t_done_short) == pytest.approx(12.0)

    with pytest.raises(ValueError):
        clean_pa_rows(rows, delivery_mode="invalid")


# ------------------------------------------------------------------ 4. R4a verification & analysis
def test_r4a_verify_ce_llf_matches_registered_passes_and_hard_fails(tmp_path: Path):
    sds = [_dummy_site_day(n=8, site="caltech", day=4), _dummy_site_day(n=9, site="jpl", day=5)]
    seeds = [60000, 60001, 60002, 60003, 60004]
    cells = [c for _, c in r4a_cells()]
    reg_path = tmp_path / "reg_t2.jsonl"
    run_t2(sds, seeds, reg_path, cells=cells, policies=("ce_llf",), workers=1)
    reg_rows = load_rows_file(reg_path)

    # Exact match passes
    ver = verify_ce_llf_matches_registered(sds, reg_rows, seeds=seeds, cells=cells)
    assert ver["passed"] is True
    assert ver["n_seeds"] == 5
    assert ver["n_rows_checked"] == 15

    # Perturbing one registered row hard-fails
    tampered = [dict(r) for r in reg_rows]
    for r in tampered:
        if r["policy"] == "ce_llf":
            r["R_avoid_kwh_per100"] = float(r["R_avoid_kwh_per100"]) + 0.01
            break
    with pytest.raises(RuntimeError, match="identity check failed"):
        verify_ce_llf_matches_registered(sds, tampered, seeds=seeds, cells=cells)

    # Different site-day pool hard-fails
    sds_other = [_dummy_site_day(n=12, site="caltech", day=4), _dummy_site_day(n=9, site="jpl", day=5)]
    with pytest.raises(RuntimeError, match="identity check failed"):
        verify_ce_llf_matches_registered(sds_other, reg_rows, seeds=seeds, cells=cells)


def test_analyse_r4a_r4b_r4c_on_tiny_rows_files(tmp_path: Path):
    clusters = [("caltech", "2019-11-04"), ("caltech", "2019-11-05"), ("jpl", "2019-11-04")]
    seeds = list(range(60000, 60012))

    # ---- R4a tiny rows: registered (bound, ce_llf, pop_mpc, guarded_mpc_e1) + new (mpc_ce)
    reg_rows = []
    mpc_rows = []
    for idx, seed in enumerate(seeds):
        site, dt = clusters[idx % len(clusters)]
        jitter = float(idx % 3) * 0.2
        for _, cell in r4a_cells():
            cid = cell.cell_id
            sha = f"sha_{cid}_{seed}"
            reg_rows.append({
                "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                "policy": "bound", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                "R_avoid_kwh_per100": 0.0, "deadline_miss_count_per100": 10.0,
                "bound_short_count": 2,
            })
            # Residual: ce_llf=20, mpc_ce=16, pop_mpc=13, guarded_mpc_e1=8
            # Steps: planning=4, shared_hedging=3, targeting=5, total=12
            # Misses: bound=10; ce_llf=40, mpc_ce=34, pop_mpc=30, guarded_mpc_e1=22
            # Avoidable misses: 30, 24, 20, 12 -> steps: 6, 4, 8, total=18
            for pol, rval, mval in (
                ("ce_llf", 20.0, 40.0),
                ("pop_mpc", 13.0, 30.0),
                ("guarded_mpc_e1", 8.0, 22.0),
            ):
                reg_rows.append({
                    "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                    "policy": pol, "site": site, "date": dt, "N": 20, "A_sha256": sha,
                    "R_avoid_kwh_per100": rval + jitter,
                    "deadline_miss_count_per100": mval + jitter,
                    "bound_short_count": 2,
                })
            mpc_rows.append({
                "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                "policy": "mpc_ce", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                "R_avoid_kwh_per100": 16.0 + jitter,
                "deadline_miss_count_per100": 34.0 + jitter,
                "bound_short_count": 2,
            })

    p_reg = tmp_path / "reg.jsonl"
    p_mpc = tmp_path / "mpc.jsonl"
    p_reg.write_text("\n".join(json.dumps(r) for r in reg_rows) + "\n")
    p_mpc.write_text("\n".join(json.dumps(r) for r in mpc_rows) + "\n")

    r4a = analyse_r4a_rows(
        load_rows_file(p_mpc),
        load_rows_file(p_reg),
        clustered=True,
        n_boot=500,
        boot_seed=R4A_BOOT_SEED,
        require_nonempty=True,
    )
    assert set(r4a["by_label"]) == {"reference", "tight15", "tight60"}
    ref_a = r4a["by_label"]["reference"]
    assert ref_a["n_seeds"] == 12
    assert ref_a["n_clusters"] == 3
    r_steps = ref_a["R_avoid_kwh_per100"]["steps"]
    assert r_steps["planning"]["value"] == pytest.approx(4.0)
    assert r_steps["shared_hedging"]["value"] == pytest.approx(3.0)
    assert r_steps["targeting"]["value"] == pytest.approx(5.0)
    assert ref_a["R_avoid_kwh_per100"]["total_gain"]["value"] == pytest.approx(12.0)
    assert r_steps["planning"]["excludes_zero"] is True
    assert ref_a["R_avoid_kwh_per100"]["credit"] == "planning,shared_hedging,targeting"

    am_steps = ref_a["avoidable_deadline_misses_per100"]["steps"]
    assert am_steps["planning"]["value"] == pytest.approx(6.0)
    assert am_steps["shared_hedging"]["value"] == pytest.approx(4.0)
    assert am_steps["targeting"]["value"] == pytest.approx(8.0)
    assert ref_a["avoidable_deadline_misses_per100"]["means"]["ce_llf"]["value"] == pytest.approx(30.2)

    # Cluster mismatch in R4a hard-fails
    bad_mpc = [dict(r) for r in mpc_rows]
    bad_mpc[0]["site"] = "wrong_site"
    with pytest.raises(AnalysisError, match="cluster mismatch"):
        analyse_r4a_rows(bad_mpc, reg_rows, clustered=True, n_boot=200)

    # ---- R4b tiny rows + round 3 M6 join
    r4b_rows = []
    m6_rows = []
    for idx, seed in enumerate(seeds):
        site, dt = clusters[idx % len(clusters)]
        jitter = float(idx % 3) * 0.1
        for _, cell in r4b_cells():
            cid = cell.cell_id
            sha = f"sha_b_{cid}_{seed}"
            for target_list in (r4b_rows, m6_rows):
                target_list.append({
                    "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                    "policy": "bound", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                    "R_avoid_kwh_per100": 0.0, "deadline_miss_count_per100": 5.0,
                    "bound_short_count": 1,
                })
            # pop_mpc = 14.0 (misses 25.0), pop_mpc_g0 = 16.5 (misses 29.0) -> guard on - off = -2.5, -4.0
            # guarded_mpc_e1_g0 = 10.5 (misses 20.0) -> targeted_g0 - shared_g0 = -6.0, -9.0
            r4b_rows.append({
                "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                "policy": "pop_mpc", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                "R_avoid_kwh_per100": 14.0 + jitter, "deadline_miss_count_per100": 25.0 + jitter,
                "bound_short_count": 1,
            })
            r4b_rows.append({
                "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                "policy": "pop_mpc_g0", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                "R_avoid_kwh_per100": 16.5 + jitter, "deadline_miss_count_per100": 29.0 + jitter,
                "bound_short_count": 1,
            })
            m6_rows.append({
                "mode": "frozen", "study_family": "F0R", "seed": seed, "cell_id": cid,
                "policy": "guarded_mpc_e1_g0", "site": site, "date": dt, "N": 20, "A_sha256": sha,
                "R_avoid_kwh_per100": 10.5 + jitter, "deadline_miss_count_per100": 20.0 + jitter,
                "bound_short_count": 1,
            })

    r4b = analyse_r4b_rows(
        r4b_rows,
        m6_rows=m6_rows,
        clustered=True,
        n_boot=500,
        boot_seed=R4B_BOOT_SEED,
        require_join=True,
    )
    assert set(r4b["by_label"]) == {"reference", "tight"}
    ref_b = r4b["by_label"]["reference"]
    assert ref_b["R_avoid_kwh_per100"]["guard_on_minus_guard_off"]["value"] == pytest.approx(-2.5)
    assert ref_b["avoidable_deadline_misses_per100"]["guard_on_minus_guard_off"]["value"] == pytest.approx(-4.0)
    joined = ref_b["targeted_g0_minus_shared_g0"]
    assert joined["joined"] is True
    assert joined["n_seeds"] == 12
    assert joined["R_avoid_kwh_per100"]["targeted_g0_minus_shared_g0"]["value"] == pytest.approx(-6.0)
    assert joined["avoidable_deadline_misses_per100"]["targeted_g0_minus_shared_g0"]["value"] == pytest.approx(-9.0)

    # Cluster key mismatch on joined round 3 rows hard-fails
    bad_m6 = [dict(r) for r in m6_rows]
    for r in bad_m6:
        if r["policy"] == "guarded_mpc_e1_g0":
            r["date"] = "2019-12-31"
            break
    with pytest.raises(AnalysisError, match="cluster mismatch"):
        analyse_r4b_rows(r4b_rows, m6_rows=bad_m6, clustered=True, n_boot=200, require_join=True)

    # ---- R4c T2 analysis & side-by-side comparison
    r4c_t2 = analyse_r4c_t2_rows(
        reg_rows,
        cell_id=H1_CELL_ID,
        clustered=True,
        n_boot=500,
        boot_seed=R4C_BOOT_SEED,
    )
    # ce_llf=20+j, pop_mpc=13+j, guarded_mpc_e1=8+j -> oblivious_gain=7, total_gain=12, share=7/12
    assert r4c_t2["R_avoid_kwh_per100"]["oblivious_gain"]["value"] == pytest.approx(7.0)
    assert r4c_t2["R_avoid_kwh_per100"]["total_gain"]["value"] == pytest.approx(12.0)
    assert r4c_t2["shared_rate_share"]["value"] == pytest.approx(7.0 / 12.0)
    assert r4c_t2["avoidable_deadline_misses_per100"]["guarded_mpc_e1"]["value"] == pytest.approx(12.2)

    fake_t1 = {"pooled": {"17:00": {"30": {"share": 0.45, "share_ci": [0.40, 0.50], "n_site_days": 10, "n_pop_sessions": 50, "n_regime_sessions": 22}}}}
    reg_t1 = {"pooled": {"17:00": {"30": {"share": 0.40, "share_ci": [0.35, 0.45], "n_site_days": 10, "n_pop_sessions": 60, "n_regime_sessions": 24}}}}
    reg_t2_an = {"t2": {"h1": {"n_seeds": 12, "mean_ce_llf": 19.0, "mean_pop_mpc": 14.0, "mean_guarded_mpc_e1": 9.0, "oblivious_gain": 5.0, "total_gain": 10.0, "share": 0.50, "share_ci": [0.3, 0.7]}}}
    comp = build_r4c_comparison(
        dataset="acn",
        variant_name="need_mode=delivered",
        variant_t1=fake_t1,
        variant_n_t2_site_days=90,
        variant_t2=r4c_t2,
        registered_t1=reg_t1,
        registered_t2_analysis=reg_t2_an,
        registered_n_t2_site_days=100,
        registered_t2_clustered=r4c_t2,
    )
    assert comp["t1_17_30"]["variant_minus_registered_share"] == pytest.approx(0.05)
    assert comp["eligible_t2_site_days"]["variant_minus_registered"] == -10
    assert comp["change_vs_registered"]["shared_rate_share"] == pytest.approx(7.0 / 12.0 - 0.50)
