"""Benchmark levels L0–L4 + forces, as pure functions over engine run dirs.

Conventions (HBench SPEC v1.0):
  - sparse h5 schema: entries / atom_pairs (Rx,Ry,Rz,i,j) / chunk_boundaries /
    chunk_shapes (M,N); DM key = 'entries_spin0' (per-spin density matrix).
  - H entries in eV (openmx-deeph export); S, DM dimensionless.
  - gauge correction removes the mu*S component before H comparisons.
"""
import os
# MUST limit BLAS threads before numpy import (login-node etiquette; also faster
# for these small dense problems — multi-thread spin is counterproductive).
for _v in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS',
           'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
    os.environ.setdefault(_v, '1')
import re
import glob as _glob
import numpy as np
import h5py

HA2EV = 27.2113845
BOHR2ANG = 0.529177210903
HA_BOHR_TO_MEV_ANG = HA2EV / BOHR2ANG * 1e3   # Hartree/Bohr -> meV/Ang
KPTS = [(0., 0., 0.), (.5, 0., 0.), (0., .5, 0.), (0., 0., .5),
        (.5, .5, .5), (.25, .25, .25)]

OVERLAP_FILE = 'overlap.h5'
H_PRED_FILE = 'hamiltonian_pred.h5'
H_FINAL_FILE = 'hamiltonians_step_final.h5'
DM_STEP1_FILE = 'density_matrixs_step0001.h5'
H_STEP1_FILE = 'hamiltonians_step0001.h5'
FERMI_WINDOW_EV = 2.0


def find_overlap(base, sid, primary_method, probe_methods=('olp', 'diag', 'e9')):
    """Locate overlap.h5 for sid; S is model-independent so any run's copy works.

    Model run dirs (e.g. pure-infer variants) may lack overlap.h5; the canonical
    copy lives in olp/ or diag/.
    """
    for m in (primary_method,) + probe_methods:
        p = os.path.join(base, m, sid, OVERLAP_FILE)
        if os.path.exists(p):
            return p
    raise FileNotFoundError(
        f'overlap.h5 not found for {sid} in {primary_method} or {probe_methods}')


# ---------------------------------------------------------------- io helpers
def load_sparse(h5_path, key='entries'):
    with h5py.File(h5_path, 'r') as f:
        return (f[key][:].copy(), f['atom_pairs'][:].copy(),
                f['chunk_boundaries'][:].copy(), f['chunk_shapes'][:].copy())


def infer_orbitals(ap, cs):
    """Per-atom orbital counts from onsite block shapes (uniform-basis assumed)."""
    norbs = {}
    for k in range(len(ap)):
        Rx, Ry, Rz, i, j = (int(x) for x in ap[k])
        if Rx == 0 and Ry == 0 and Rz == 0 and i == j:
            norbs[i] = int(cs[k][0])
    if not norbs:
        raise ValueError('no onsite blocks found; cannot infer orbital counts')
    return norbs


def k_matrix(ap, cb, cs, entries, norbs, kpt):
    """Bloch-summed matrix at fractional k (complex; Hermitian if blocks are)."""
    natom = max(norbs)
    N = sum(norbs[i] for i in sorted(norbs))
    offs = {}
    o = 0
    for i in sorted(norbs):
        offs[i] = o
        o += norbs[i]
    A = np.zeros((N, N), dtype=complex)
    phase = np.exp(2j * np.pi * (ap[:, 0] * kpt[0] + ap[:, 1] * kpt[1]
                                  + ap[:, 2] * kpt[2]))
    for k in range(len(ap)):
        s, e = int(cb[k]), int(cb[k + 1])
        M, L = int(cs[k][0]), int(cs[k][1])
        b = entries[s:e].reshape(M, L) * phase[k]
        i, j = int(ap[k][3]), int(ap[k][4])
        A[offs[i]:offs[i] + M, offs[j]:offs[j] + L] += b
    return A


def gauge_correct(h1, h2, S):
    """Gauge-corrected |h2-h1| (removes mu*S) and mu."""
    d = h2 - h1
    mu = np.dot(d, S) / np.dot(S, S)
    return np.abs(d - mu * S), float(mu)


def deeph_mask(S, ap, cb, cs, thr=1e-10):
    """DeepH-style overlap-threshold mask (l-sub-block granularity, onsite kept)."""
    l_blocks = {'s': (0, 2), 'p': (2, 8), 'd': (8, 13)}
    mask = np.zeros(len(S), dtype=bool)
    for idx in range(len(ap)):
        s, e = int(cb[idx]), int(cb[idx + 1])
        M, N = int(cs[idx, 0]), int(cs[idx, 1])
        ia, ja = int(ap[idx, 3]), int(ap[idx, 4])
        if ia == ja and ap[idx, 0] == 0 and ap[idx, 1] == 0 and ap[idx, 2] == 0:
            mask[s:e] = True
            continue
        blk = S[s:e].reshape(M, N)
        for l1, (a1, b1) in l_blocks.items():
            for l2, (a2, b2) in l_blocks.items():
                if a1 >= M or a2 >= N:
                    continue
                sub = blk[a1:min(b1, M), a2:min(b2, N)]
                if sub.size and np.max(np.abs(sub)) > thr:
                    for ii in range(a1, min(b1, M)):
                        for jj in range(a2, min(b2, N)):
                            mask[s + ii * N + jj] = True
    return mask


def herm_max(ap, cb, cs, entries):
    """Max block asymmetry |H_ij(R) - H_ji(-R)^T| (R-space, exact)."""
    idx = {tuple(int(x) for x in ap[k]): k for k in range(len(ap))}
    mx = 0.0
    for k in range(len(ap)):
        Rx, Ry, Rz, i, j = (int(x) for x in ap[k])
        mk = (-Rx, -Ry, -Rz, j, i)
        if mk not in idx:
            continue
        s1, e1 = int(cb[k]), int(cb[k + 1])
        k2 = idx[mk]
        s2 = int(cb[k2])
        b1 = entries[s1:e1]
        b2 = entries[s2:s2 + (e1 - s1)]
        if len(b1) == len(b2):
            M, L = int(cs[k][0]), int(cs[k][1])
            mx = max(mx, float(np.max(np.abs(b1.reshape(M, L)
                                            - b2.reshape(L, M).T))))
    return mx


def read_forces(rundir):
    """Forces (Ha/Bohr) from openmx.md, else the <coordinates.forces> block."""
    p = os.path.join(rundir, 'openmx.md')
    if os.path.exists(p):
        lines = open(p).readlines()
        na = int(lines[0].split()[0])
        f = np.zeros((na, 3))
        for i, line in enumerate(lines[2:2 + na]):
            t = line.split()
            f[i] = [float(t[4]), float(t[5]), float(t[6])]
        return f
    p = os.path.join(rundir, 'openmx.out')
    forces, inb = [], False
    for line in open(p, errors='replace'):
        if '<coordinates.forces' in line:
            inb = True
            continue
        if 'coordinates.forces>' in line:
            break
        if inb:
            t = line.split()
            if len(t) >= 8 and t[0].isdigit():
                forces.append([float(t[5]), float(t[6]), float(t[7])])
    if not forces:
        raise FileNotFoundError(f'no forces in {rundir}')
    return np.array(forces)


def parse_run_resid(rundir):
    """SCF residual trajectory from openmx.std or openmx.out."""
    for fname in ('openmx.std', 'openmx.out'):
        p = os.path.join(rundir, fname)
        if not os.path.exists(p):
            continue
        txt = open(p, errors='replace').read()
        r = [float(x) for x in
             re.findall(r'SCF=\s*\d+\s+NormRD=\s*([0-9.eE+-]+)', txt)]
        if not r:
            r = [float(x) for x in re.findall(r'NormRD\s*=\s*([0-9.eE+-]+)', txt)]
        if r:
            return r
    return []


def _last_ev(rundir):
    c = sorted(_glob.glob(os.path.join(rundir, 'eigenvalues_step*.h5')))
    return c[-1] if c else None


# ---------------------------------------------------------------- levels
# physical sanity bound: |H| above this (eV) is finite-but-garbage (OOD blow-up
# observed at 1e19 eV on rattle-0.1A structures; real matrix elements < 1e3 eV)
H_PHYSICAL_MAX_EV = 1e4


def level_L0(d_model, d_ref, base=None, sid=None):
    """Physical legality of model H_pred (+ reference sanity).

    base/sid enable overlap fallback to other method dirs when the model dir
    lacks overlap.h5 (pure-infer variants).
    """
    if base and sid:
        olp = find_overlap(base, sid, os.path.basename(os.path.dirname(d_model)))
        Se, Sap, Scb, Scs = load_sparse(olp)
    else:
        Se, Sap, Scb, Scs = load_sparse(os.path.join(d_model, OVERLAP_FILE))
    Hpe, Hpap, Hpcb, Hpcs = load_sparse(os.path.join(d_model, H_PRED_FILE))
    Hre, Hrap, Hrcb, Hrcs = load_sparse(os.path.join(d_ref, H_FINAL_FILE))
    norbs = infer_orbitals(Sap, Scs)
    out = {'L0_nan': int(not (np.all(np.isfinite(Se))
                              and np.all(np.isfinite(Hpe)))),
           'L0_herm_Hpred_ev': herm_max(Hpap, Hpcb, Hpcs, Hpe),
           'L0_herm_Href_ev': herm_max(Hrap, Hrcb, Hrcs, Hre),
           # finite-but-garbage: |H_pred| beyond physical range (OOD blow-up)
           'L0_garbage': int(np.max(np.abs(Hpe)) > H_PHYSICAL_MAX_EV),
           'L0_absmax_Hpred_ev': float(np.max(np.abs(Hpe)))}
    Sg = k_matrix(Sap, Scb, Scs, Se, norbs, (0., 0., 0.))
    w = np.linalg.eigvalsh(0.5 * (Sg + Sg.conj().T))
    out['L0_kappa_S'] = float(w[-1] / w[0]) if w[0] > 0 else np.inf
    out['L0_lambda_min'] = float(w[0])
    try:
        DMe, Dmap, DMcb, DMcs = load_sparse(
            os.path.join(d_model, DM_STEP1_FILE), 'entries_spin0')
        out['L0_trPS'] = float(np.dot(DMe, Se)) if len(DMe) == len(Se) else np.nan
    except Exception:
        out['L0_trPS'] = np.nan
    ctx = dict(S=(Se, Sap, Scb, Scs), Hp=(Hpe, Hpap, Hpcb, Hpcs),
               Hr=(Hre, Hrap, Hrcb, Hrcs), norbs=norbs)
    return out, ctx


def _last_glob(d, pattern):
    c = sorted(_glob.glob(os.path.join(d, pattern)))
    return c[-1] if c else None


def read_energy_eV(d):
    """Total energy [eV]: openmx.ene col-15 (Hartree) or openmx.out 'Utot.' line."""
    ene = os.path.join(d, 'openmx.ene')
    if os.path.exists(ene):
        with open(ene) as f:
            return float(f.readline().split()[14]) * HA2EV
    out = os.path.join(d, 'openmx.out')
    with open(out, errors='replace') as f:
        for line in f:
            if line.strip().startswith('Utot.'):
                return float(line.split()[1]) * HA2EV
    raise FileNotFoundError(f'no energy file in {d}')


def _observables(d_model, d_ref, base=None, sid=None):
    """Classic multi-criteria set vs reference: EV(all) / DM / density / energy.

    EV gauge-corrected: H_pred = H_ref + mu*S (entry-space projection, H in eV)
    shifts every GEP eigenvalue by mu/HA2EV Ha; removed before comparison
    (valid bands only; 1e4 padding excluded).
    """
    out = {}
    try:
        pm = _last_glob(d_model, 'eigenvalues_step*.h5')
        pr = _last_glob(d_ref, 'eigenvalues_step*.h5')
        with h5py.File(pm, 'r') as f:
            e1 = f['eigenvalues'][:][0].copy(); c1 = float(f['chemical_potential'][()])
        with h5py.File(pr, 'r') as f:
            e2 = f['eigenvalues'][:][0].copy(); c2 = float(f['chemical_potential'][()])
        nb = min(e1.shape[1], e2.shape[1])
        mu_Ha = 0.0
        try:
            with h5py.File(os.path.join(d_model, H_PRED_FILE), 'r') as fm:
                hpm = fm['entries'][:]
            with h5py.File(os.path.join(d_ref, H_FINAL_FILE), 'r') as fr:
                hrr = fr['entries'][:]
            olp = None
            if base and sid:
                try:
                    olp = find_overlap(base, sid, os.path.basename(os.path.dirname(d_model)))
                except Exception:
                    olp = None
            if olp is None or not os.path.exists(olp):
                olp = os.path.join(d_model, OVERLAP_FILE)
            if os.path.exists(olp) and len(hpm) == len(hrr):
                with h5py.File(olp, 'r') as f:
                    S = f['entries'][:]
                if len(S) == len(hpm):
                    mu_Ha = (np.dot(hpm - hrr, S) / np.dot(S, S)) / HA2EV
        except Exception:
            mu_Ha = 0.0
        valid = (e1[:, :nb] < 1e4) & (e2[:, :nb] < 1e4)
        a_ev = (e1[:, :nb] - mu_Ha) * HA2EV
        b_ev = e2[:, :nb] * HA2EV
        out['ev_all_mae_uev'] = float(np.abs(a_ev[valid] - b_ev[valid]).mean() * 1e6)
    except Exception:
        out['ev_all_mae_uev'] = np.nan
    try:
        pm = _last_glob(d_model, 'density_matrixs_step*.h5')
        pr = _last_glob(d_ref, 'density_matrixs_step*.h5')
        with h5py.File(pm, 'r') as f:
            r1 = f['entries_spin0'][:].copy()
        with h5py.File(pr, 'r') as f:
            r2 = f['entries_spin0'][:].copy()
        if len(r1) == len(r2):
            out['dm_mae'] = float(np.abs(r2 - r1).mean())
    except Exception:
        out['dm_mae'] = np.nan
    try:
        pm = _last_glob(d_model, 'density_step*.h5')
        pr = _last_glob(d_ref, 'density_step*.h5')
        with h5py.File(pm, 'r') as f:
            a = f['density'][:].copy()
        with h5py.File(pr, 'r') as f:
            b = f['density'][:].copy()
        if a.shape == b.shape:
            out['rho_mae'] = float(np.abs(b - a).mean())
    except Exception:
        out['rho_mae'] = np.nan
    try:
        e1 = read_energy_eV(d_model)
        e2 = read_energy_eV(d_ref)
        f1 = read_forces(d_model)
        out['ediff_uev_atom'] = (e1 - e2) / len(f1) * 1e6
    except Exception:
        out['ediff_uev_atom'] = np.nan
    return out


def level_L1(ctx, d_model=None, d_ref=None, base=None, sid=None):
    S, Hp, Hr = ctx['S'], ctx['Hp'], ctx['Hr']
    mask = deeph_mask(S[0], S[1], S[2], S[3])
    dH, mu = gauge_correct(Hp[0], Hr[0], S[0])
    out = {'L1_h_mae_uev': float(dH[mask].mean() * 1e6),
           'L1_gauge_mu_ev': mu}
    if d_model and d_ref:
        out.update(_observables(d_model, d_ref, base=base, sid=sid))
    return out


def level_L2(ctx, d_model, d_ref, n_occ):
    S, Hp, Hr = ctx['S'], ctx['Hp'], ctx['Hr']
    norbs = ctx['norbs']
    dPs = []
    for kpt in KPTS:
        Sk = k_matrix(S[1], S[2], S[3], S[0], norbs, kpt)
        Hk_p = k_matrix(Hp[1], Hp[2], Hp[3], Hp[0], norbs, kpt)
        Hk_r = k_matrix(Hr[1], Hr[2], Hr[3], Hr[0], norbs, kpt)
        Hk_p = 0.5 * (Hk_p + Hk_p.conj().T)
        Hk_r = 0.5 * (Hk_r + Hk_r.conj().T)
        w, V = np.linalg.eigh(Sk)
        Sinv_half = (V * (1.0 / np.sqrt(np.clip(w, 1e-12, None)))).dot(V.conj().T)
        _, C1 = np.linalg.eigh(Sinv_half @ Hk_p @ Sinv_half)
        _, C2 = np.linalg.eigh(Sinv_half @ Hk_r @ Sinv_half)
        W1, W2 = C1[:, :n_occ], C2[:, :n_occ]
        dPs.append(np.linalg.norm(W1 @ W1.conj().T - W2 @ W2.conj().T, 'fro')
                   / np.sqrt(n_occ))
    out = {'L2_d_P_max': float(np.max(dPs))}
    # Fermi-window EV MAE from h5 (ChemP-aligned)
    try:
        pm, pr = _last_ev(d_model), _last_ev(d_ref)
        if pm and pr:
            with h5py.File(pm, 'r') as f:
                e1 = f['eigenvalues'][:][0].copy()
                c1 = float(f['chemical_potential'][()])
            with h5py.File(pr, 'r') as f:
                e2 = f['eigenvalues'][:][0].copy()
                c2 = float(f['chemical_potential'][()])
            nb = min(e1.shape[-1], e2.shape[-1])
            a = (e1[:, :nb] - c1) * HA2EV
            b = (e2[:, :nb] - c2) * HA2EV
            win = np.abs(b) <= FERMI_WINDOW_EV
            out['L2_ev_fermi_mae_ev'] = float(np.abs(a[win] - b[win]).mean())
    except Exception:
        out['L2_ev_fermi_mae_ev'] = np.nan
    return out


def level_L3(d_model, d_warm, ctx, n_occ):
    """One-step fixed-point defect: warm continuation's step-1 vs model's step-1."""
    try:
        P0e, P0ap, P0cb, P0cs = load_sparse(
            os.path.join(d_model, DM_STEP1_FILE), 'entries_spin0')
        P1e, P1ap, P1cb, P1cs = load_sparse(
            os.path.join(d_warm, DM_STEP1_FILE), 'entries_spin0')
        H1e, H1ap, H1cb, H1cs = load_sparse(
            os.path.join(d_warm, H_STEP1_FILE))
    except Exception as e:
        return {'L3_error': str(e)}
    S, Hp, norbs = ctx['S'], ctx['Hp'], ctx['norbs']
    out = {}
    rPs = []
    for kpt in KPTS[:4]:
        Sk = k_matrix(S[1], S[2], S[3], S[0], norbs, kpt)
        ws, Vs = np.linalg.eigh(0.5 * (Sk + Sk.conj().T))
        Sh = (Vs * np.sqrt(np.clip(ws, 1e-12, None))).dot(Vs.conj().T)
        Pk0 = k_matrix(P0ap, P0cb, P0cs, P0e, norbs, kpt)
        Pk1 = k_matrix(P1ap, P1cb, P1cs, P1e, norbs, kpt)
        D = Pk1 - Pk0
        rPs.append(np.linalg.norm(Sh @ D @ Sh, 'fro') / np.sqrt(n_occ))
    out['L3_r_P_max'] = float(np.max(rPs))
    dH, mu = gauge_correct(Hp[0], H1e, S[0])
    out['L3_r_H_mae_uev'] = float(dH.mean() * 1e6)
    out['L3_r_H_mu_ev'] = mu
    Sg = k_matrix(S[1], S[2], S[3], S[0], norbs, (0., 0., 0.))
    Pg = k_matrix(P0ap, P0cb, P0cs, P0e, norbs, (0., 0., 0.))
    Hg = k_matrix(H1ap, H1cb, H1cs, H1e, norbs, (0., 0., 0.))
    C = Hg @ Pg @ Sg - Sg @ Pg @ Hg
    out['L3_r_comm_rel'] = float(np.linalg.norm(C, 'fro')
                                  / np.linalg.norm(Hg, 'fro'))
    return out


def level_L4(d_cold, d_warm):
    rw = parse_run_resid(d_warm)
    rc = parse_run_resid(d_cold)
    return {'L4_warm_iters': len(rw),
            'L4_cold_iters': len(rc),
            'L4_warm_resid2': rw[1] if len(rw) > 1 else np.nan}


def level_force(d_model, d_ref):
    try:
        fm = read_forces(d_model)
        fr = read_forces(d_ref)
        if len(fm) == len(fr):
            return {'F_frmse_mev': float(np.sqrt(np.mean((fm - fr) ** 2)))
                    * HA_BOHR_TO_MEV_ANG}
    except Exception:
        pass
    return {'F_frmse_mev': np.nan}


# ---------------------------------------------------------------- driver
def infer_n_occ(d_model, base=None, sid=None):
    """Occupied bands per spin from Tr(P S) of the model's step-1 DM.

    Needs the overlap; diag-* run dirs do not carry overlap.h5 (engine
    writes it only under olp/), so base/sid enable the find_overlap
    fallback. Without it this used to raise, run_bench silently fell back
    to n_occ=1, and every L2_d_P_max measured the LOWEST-eigenvector
    rotation instead of the occupied-subspace projector (caught 2026-08-30
    by exact 6-digit match of an n_occ=1 recomputation).
    """
    try:
        DMe, _, _, _ = load_sparse(os.path.join(d_model, DM_STEP1_FILE),
                                   'entries_spin0')
        olp = os.path.join(d_model, OVERLAP_FILE)
        if not os.path.exists(olp) and base and sid:
            olp = find_overlap(base, sid,
                               os.path.basename(os.path.dirname(d_model)))
        Se, _, _, _ = load_sparse(olp)
        if len(DMe) == len(Se):
            return max(1, int(round(float(np.dot(DMe, Se)))))
    except Exception:
        pass
    return None


def run_bench(base, model='diag', ref='e9', warm=None, cold=None,
              tests=('L0', 'L1', 'L2', 'L3', 'L4', 'force'),
              n_occ=None, sids=None, out=None, verbose=True):
    """Run all requested levels for every structure; returns (rows, meta).

    base:    run root containing <method>/<sid>/ dirs
    model:   method dir of the model under test (has hamiltonian_pred.h5)
    ref:     reference method dir (has hamiltonians_step_final.h5)
    warm:    warm SCF continuation dir (for L3/L4); default None disables L3/L4
    cold:    cold SCF baseline dir (for L4)
    """
    d_model_root = os.path.join(base, model)
    if sids is None:
        # only dirs that actually contain a hamiltonian_pred.h5 (the model output)
        sids = sorted(d for d in os.listdir(d_model_root)
                      if os.path.isfile(os.path.join(d_model_root, d,
                                                     H_PRED_FILE)))
    if n_occ is None:
        n_occ = infer_n_occ(os.path.join(d_model_root, sids[0]),
                            base=base, sid=sids[0])
    if n_occ is None:
        # LOUD: silent n_occ=1 fallback corrupted every historical
        # L2_d_P_max into a lowest-eigenvector rotation (see infer_n_occ)
        print(f"WARNING: n_occ inference failed for model dir {model!r}; "
              f"L2 d_P falls back to n_occ=1 (lowest eigenvector only). "
              f"Pass --n-occ to set the occupied-band count explicitly.",
              flush=True)
        n_occ = 1

    rows = []
    for n, sid in enumerate(sids):
        d_m = os.path.join(base, model, sid)
        d_r = os.path.join(base, ref, sid)
        d_w = os.path.join(base, warm, sid) if warm else None
        d_c = os.path.join(base, cold, sid) if cold else None
        row = dict(sid=sid)
        try:
            ctx = None
            if 'L0' in tests:
                l0, ctx = level_L0(d_m, d_r, base=base, sid=sid)
                row.update(l0)
            if 'L1' in tests:
                row.update(level_L1(ctx, d_m, d_r, base=base, sid=sid))
            if 'L2' in tests:
                row.update(level_L2(ctx, d_m, d_r, n_occ))
            if 'L3' in tests and d_w:
                row.update(level_L3(d_m, d_w, ctx, n_occ))
            if 'L4' in tests and d_c and d_w:
                row.update(level_L4(d_c, d_w))
            if 'force' in tests:
                row.update(level_force(d_m, d_r))
        except Exception as e:
            row['error'] = str(e)
        rows.append(row)
        if verbose and ((n + 1) % 10 == 0 or n + 1 == len(sids)):
            print(f"[{n + 1}/{len(sids)}] done", flush=True)

    meta = dict(base=base, model=model, ref=ref, warm=warm, cold=cold,
                n_occ=n_occ, n_structures=len(rows), tests=','.join(tests))
    try:
        from .report import fingerprint_predictions
        fp = fingerprint_predictions(base, model, [r['sid'] for r in rows])
        meta['pred_digest'] = fp['digest']
    except Exception:
        pass
    if out:
        _write_outputs(rows, meta, out)
    return rows, meta


def _write_outputs(rows, meta, out):
    import csv
    os.makedirs(out, exist_ok=True)
    keys = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    with open(os.path.join(out, 'bench_summary.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    from .report import build_model_card
    card = build_model_card(rows, meta)
    with open(os.path.join(out, 'model_card.md'), 'w') as f:
        f.write(card)
