"""Provenance manifest + post-run assertions.

Lessons encoded here (plan-acc-dft.md §17.3):
  - the Jul6→Aug25 binary difference alone was a 5x effect → binary md5 pinned;
  - warm restarts silently degrade to cold when hamiltonian_pred.h5 is absent
    (P0 trap) → presence + read-message asserted per run;
  - cold baselines must NOT read H_pred → absence asserted.
"""
import hashlib
import json
import os
import re

WARM_READ_MSG = re.compile(r'read hamiltonians from hamiltonian_pred\.h5', re.I)

# Kick-out classifier (plan-acc-dft.md §14.2): resid at SCF step 2 above this
# threshold means the first mixing step ejected the iterate from the basin.
KICKOUT_RESID2 = 0.05


def md5_of(path, block=1 << 20):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(block), b''):
            h.update(chunk)
    return h.hexdigest()


def model_fingerprint(model_dir, exclude_suffixes=('.log', '.tar.gz')):
    """Fingerprint a deepx model dir: hash every regular file by relpath.

    Real layout has params/best.pytree/epoch_* — the .pytree is a DIRECTORY
    of epoch files, so we hash files, not *.pytree names. Symlinked dirs are
    followed (E1 per-epoch model dirs symlink pytrees) with a cycle guard.
    Two copies of identical content share a fingerprint by design: model
    identity = content, not location.
    """
    model_dir = os.path.abspath(model_dir)
    parts = []
    seen_dirs = set()
    for root, dirs, files in os.walk(model_dir, followlinks=True):
        rp = os.path.realpath(root)
        if rp in seen_dirs:          # symlink cycle guard
            dirs[:] = []
            continue
        seen_dirs.add(rp)
        dirs.sort()
        for fn in sorted(files):
            if fn.endswith(exclude_suffixes):
                continue             # huge logs/archives: not identity-relevant
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, model_dir)
            if os.path.islink(p) and not os.path.exists(p):
                parts.append(f'{rel}:BROKENLINK')
                continue
            parts.append(f'{rel}:{md5_of(p)}')
    if not parts:
        raise ValueError(f'no fingerprintable files under {model_dir} '
                         f'(expected params/*.pytree/epoch_*, train.toml)')
    return {'dir': model_dir, 'n_files': len(parts),
            'sha256': hashlib.sha256('\n'.join(parts).encode()).hexdigest(),
            'files': parts}


def preflight_machine(machine_json, expected_md5):
    """Assert machine.json's openmx (fp) executable is the pinned build."""
    with open(machine_json) as f:
        m = json.load(f)
    exe = (m.get('fp', {}).get('executable')
           or m.get('resources', {}).get('fp', {}).get('executable'))
    if not exe:
        return {'ok': False, 'error': 'machine.json has no fp.executable',
                'executable': None, 'md5': None, 'expected_md5': expected_md5}
    if not os.path.exists(exe):
        return {'ok': False, 'error': f'fp executable not found: {exe}',
                'executable': exe, 'md5': None, 'expected_md5': expected_md5}
    md5 = md5_of(exe)
    ok = md5 == expected_md5
    return {'ok': ok, 'executable': exe, 'md5': md5,
            'expected_md5': expected_md5,
            'error': None if ok else
            'openmx binary md5 mismatch — Scheme E not guaranteed; '
            'fix machine.json or bump EXPECTED_OPENMX_MD5 deliberately'}


def parse_scf_traj(run_dir):
    """SCF residual trajectory + elapsed wall time from an openmx run dir.

    Residuals/timing come from the first file that has them (openmx.out is
    the detailed log, openmx.std the summary); the hamiltonian_pred read
    message is searched across BOTH files — the fork prints it to .std only.
    """
    residuals, elapsed, read_hpred = [], None, False
    for fn in ('openmx.out', 'openmx.std'):
        p = os.path.join(run_dir, fn)
        if not os.path.exists(p):
            continue
        txt = open(p, errors='replace').read()
        read_hpred = read_hpred or bool(WARM_READ_MSG.search(txt))
        if not residuals:
            residuals = [float(x) for x in re.findall(
                r'SCF=\s*\d+\s+NormRD=\s*([0-9.eE+-]+)', txt)]
            if not residuals:
                residuals = [float(x) for x in re.findall(
                    r'NormRD\s*=\s*([0-9.eE+-]+)', txt)]
        if elapsed is None:
            m = re.search(r'Elapsed\.Time\.?\s+([\d.]+)', txt)
            if m:
                elapsed = float(m.group(1))
    return residuals, elapsed, read_hpred


def assert_run(kind, run_dir):
    """Post-run assertions + trajectory summary. kind: 'warm'|'cold'.

    warm: hamiltonian_pred.h5 present AND binary read it (else the warm start
          silently degraded to cold — the P0 trap).
    cold: no pred file AND no read message (else the baseline is contaminated).
    delta-family: if openmx_in.dat contains scf.HPredDelta, the run MUST have
          printed the <HPredDelta> stdout marker (else the keyword was
          silently dropped — same trap class as the GaugeAlignEDM truncation).
    """
    residuals, elapsed, read_hpred = parse_scf_traj(run_dir)
    pred_present = os.path.exists(os.path.join(run_dir, 'hamiltonian_pred.h5'))
    r2 = residuals[1] if len(residuals) > 1 else None
    delta_kw = delta_marker = False
    inp_path = os.path.join(run_dir, 'openmx_in.dat')
    if os.path.exists(inp_path):
        if 'scf.HPredDelta' in open(inp_path, errors='replace').read():
            delta_kw = True
            for fn in ('openmx.out', 'openmx.std'):
                p_ = os.path.join(run_dir, fn)
                if os.path.exists(p_) and '<HPredDelta>' in \
                        open(p_, errors='replace').read():
                    delta_marker = True
                    break
    checks = {
        'run_dir': run_dir, 'kind': kind,
        'hamiltonian_pred_present': pred_present,
        'reads_hpred': read_hpred,
        'n_scf': len(residuals),
        'resid_first': residuals[0] if residuals else None,
        'resid_second': r2,
        'kickout': (r2 is not None and r2 > KICKOUT_RESID2),
        'elapsed_s': elapsed,
    }
    checks['delta_kw'] = delta_kw
    checks['delta_marker'] = delta_marker
    if kind == 'warm':
        checks['ok'] = pred_present and read_hpred and len(residuals) > 0
        if delta_kw:
            checks['ok'] = checks['ok'] and delta_marker
    else:
        checks['ok'] = (not pred_present) and (not read_hpred) \
            and len(residuals) > 0
    return checks


def write_manifest(path, **fields):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, 'w') as f:
        json.dump(fields, f, indent=1, default=str)
