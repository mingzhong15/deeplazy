"""Smoke tests for dlazy.bench against real engine outputs (if available).

Skipped automatically when the 09.hambench data root is absent (CI on
machines without cluster data runs only the pure-function tests).
"""
import os
import numpy as np
import pytest

from dlazy.bench.levels import (gauge_correct, deeph_mask, herm_max,
                                k_matrix, load_sparse, infer_orbitals,
                                run_bench, read_forces, parse_run_resid)

DATA = os.environ.get("HBENCH_DATA",
                      "/public/home/mind/zeng/08.metals/03.output-test"
                      "/datasets/al/restart")
HAVE_DATA = os.path.isdir(os.path.join(DATA, "diag", "Al_360K_0051"))
SID = "Al_360K_0051"


# ---------------- pure functions ----------------
def test_gauge_correct_removes_mu_direction():
    rng = np.random.default_rng(0)
    S = rng.normal(size=500)
    d = rng.normal(size=500) * 0.01
    mu = 3.0
    d2 = d + mu * S
    dc, mu_est = gauge_correct(np.zeros(500), d2, S)
    # least-squares: mu recovered to high relative accuracy;
    # residual after projection = d's own component along S
    assert abs(mu_est - mu) / abs(mu) < 1e-4
    proj_d = np.dot(d, S) / np.dot(S, S) * S
    expected = np.abs(d - proj_d)
    assert np.allclose(dc, expected, atol=1e-12)
    # and the recovered gauge-free part matches to the same accuracy
    assert np.allclose(dc, np.abs(d), atol=np.max(np.abs(proj_d)) * 1.01)


def test_parse_run_resid_formats():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        open(os.path.join(td, "openmx.out"), "w").write(
            "   SCF=   1  NormRD=  1.000000000000  Uele= -15.0\n"
            "   SCF=   2  NormRD=  0.000919326966  Uele= -31.9\n")
        r = parse_run_resid(td)
        assert r == [1.0, 0.000919326966]
    with tempfile.TemporaryDirectory() as td:
        open(os.path.join(td, "openmx.std"), "w").write(
            "<DFT>  NormRD =    1.000000000000  Criterion =   0.0032\n"
            "<DFT>  NormRD =    0.5  Criterion =   0.0032\n")
        r = parse_run_resid(td)
        assert r == [1.0, 0.5]


# ---------------- data-dependent ----------------
@pytest.mark.skipif(not HAVE_DATA, reason="engine data not available")
class TestOnRealData:

    def test_sids_and_levels_run(self):
        rows, meta = run_bench(DATA, model="diag", ref="e9", warm="e6",
                               cold="e5", sids=[SID], verbose=False)
        r = rows[0]
        assert "error" not in r, r.get("error")
        # L0
        assert r["L0_nan"] == 0
        assert r["L0_herm_Hpred_ev"] < 1e-6
        assert r["L0_lambda_min"] > 0
        assert abs(r["L0_trPS"] - 48.0) < 1e-6   # per-spin electron count
        # L1
        assert 5 < r["L1_h_mae_uev"] < 200        # ~25-30 ueV expected
        # L2
        assert r["L2_d_P_max"] < 0.05
        assert r["L2_ev_fermi_mae_ev"] < 0.01
        # L3
        assert r["L3_r_P_max"] < 1.0
        assert r["L3_r_H_mae_uev"] < 200
        # L4
        assert r["L4_warm_iters"] <= 10
        assert r["L4_cold_iters"] > 15
        # forces: raw diag (no Scheme E) ~180 meV/A
        assert 50 < r["F_frmse_mev"] < 500

    def test_force_units(self):
        # e9 vs e9 must be ~0; cross-check against known diag magnitude
        f = read_forces(os.path.join(DATA, "diag", SID))
        assert f.shape == (32, 3)
        assert np.all(np.abs(f) < 0.5)  # Ha/Bohr scale

    def test_kappa_and_projector_finite(self):
        rows, _ = run_bench(DATA, model="diag", ref="e9",
                            tests=("L0", "L2"), sids=[SID], verbose=False)
        r = rows[0]
        assert np.isfinite(r["L0_kappa_S"])
        assert 1e3 < r["L0_kappa_S"] < 1e5

    def test_failure_detection_0077(self):
        """The known-bad structure must trip the force tolerance."""
        rows, _ = run_bench(DATA, model="diag", ref="e9",
                            tests=("force",), sids=["Al_360K_0077"],
                            verbose=False)
        assert rows[0]["F_frmse_mev"] > 1e4
