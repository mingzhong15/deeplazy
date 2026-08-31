"""Model-card generation for dlazy bench."""
import os
import hashlib
import numpy as np

TOLERANCES = {
    'L0_nan': 0.5,
    'L0_garbage': 0.5,
    'L0_herm_Hpred_ev': 1e-8,
    'L0_herm_Href_ev': 1e-8,
    'L0_lambda_min': 0.0,          # fail if <= 0 (handled: > tol means > 0)
    'L3_r_P_max': 1.0,
    'L3_r_H_mae_uev': 1000.0,
    'F_frmse_mev': 500.0,
    'L2_ev_fermi_mae_ev': 1.0,
}


def _md5(path, chunk=1 << 20):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def fingerprint_predictions(base, model, sids):
    """md5 of each structure's hamiltonian_pred.h5 (resolved through symlinks).

    Catches result mix-ups between model variants (identical files across
    different models = pipeline bug, see notes/0825-dlazy-bench-design.md §8).
    Returns dict with per-sid hashes + digest of the concatenated hashes.
    """
    per_sid = {}
    for sid in sids:
        p = os.path.realpath(os.path.join(base, model, sid, 'hamiltonian_pred.h5'))
        per_sid[sid] = _md5(p) if os.path.exists(p) else None
    joined = ''.join(f'{k}:{v}' for k, v in sorted(per_sid.items()) if v)
    digest = hashlib.md5(joined.encode()).hexdigest()[:12] if joined else None
    return {'per_sid': per_sid, 'digest': digest}


def build_model_card(rows, meta):
    ok = [r for r in rows if 'error' not in r]
    card = [
        f"# HBench model card: {meta['model']}",
        "",
        f"- structures: {len(ok)}/{len(rows)} ok",
        f"- reference: {meta['ref']}; warm-continuation: {meta.get('warm')}; "
        f"cold-baseline: {meta.get('cold')}",
        f"- occupied bands per spin: {meta.get('n_occ')}",
        f"- tests: {meta.get('tests')}",
        f"- predictions fingerprint (md5 digest): `{meta.get('pred_digest')}`",
        "",
        "## Metrics (median / p90 / max / failures)",
        "",
        "| level | metric | median | p90 | max | fail>tol |",
        "|---|---|---|---|---|---|",
    ]
    keys = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    for k in keys:
        if k in ('sid', 'error'):
            continue
        vals = [r[k] for r in ok
                if k in r and isinstance(r[k], (int, float)) and r[k] == r[k]]
        if not vals:
            continue
        q = np.percentile(vals, [50, 90, 100])
        tol = TOLERANCES.get(k)
        if tol is None:
            nfail = ''
        else:
            nfail = sum(1 for v in vals if v > tol)
        card.append(f"| {k.split('_')[0]} | {k} | {q[0]:.4g} | {q[1]:.4g} "
                    f"| {q[2]:.4g} | {nfail} |")
    errs = [r for r in rows if 'error' in r]
    if errs:
        card += ["", "## Errored structures", ""]
        card += [f"- {r['sid']}: {r['error']}" for r in errs]
    return '\n'.join(card) + '\n'
