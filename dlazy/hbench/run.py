"""Orchestration: render param.json → `dlazy run` → `dlazy bench` → manifest.

The engine data root (--data-root, default the cluster datasets/al) holds
restart/<method>/<sid>/ dirs; references (olp/e5/e9) that already exist are
link-reused by the engine, so a hbench run only generates the model-specific
steps (infer-<name>/diag-<name>/cont-<name>).
"""
import csv
import glob
import json
import os
import shutil
import subprocess
import sys
import time

from .protocol import PROTOCOL_VERSION, render_param, EXPECTED_OPENMX_MD5
from . import manifest as mf

DEFAULT_SETS = 'sets.json'
DEFAULT_MACHINE = 'machine.json'


def _dlazy_cmd(args):
    if args.dlazy:
        return [args.dlazy]
    exe = shutil.which('dlazy')
    if exe:
        return [exe]
    return [sys.executable, '-m', 'dlazy']


def _sh(cmd):
    print('+ ' + ' '.join(cmd), flush=True)
    return subprocess.run(cmd, check=True)


def list_sets(args):
    from .sets import SetRegistry
    reg = SetRegistry(args.sets)
    for name in sorted(reg.sets):
        s = reg.resolve(name)
        src = (f'{len(s["structures_list"])} inline'
               if isinstance(reg.sets[name]['structures'], list)
               else s['structures'])
        print(f'{name:<16s} access={s["access"]:<15s} n={len(s["structures_list"]):<3d} '
              f'sha256={s["sha256"][:12]}  {src}')


def _accel_summary(base, name):
    """Collect per-structure accel metrics from cont-<name> and e5 run dirs."""
    rows = []
    for d in sorted(glob.glob(os.path.join(base, f'cont-{name}', 'Al_*'))):
        sid = os.path.basename(d)
        warm = mf.assert_run('warm', d)
        cold_dir = os.path.join(base, 'e5', sid)
        cold = (mf.assert_run('cold', cold_dir)
                if os.path.isdir(cold_dir) else None)
        rows.append({
            'sid': sid,
            'warm_ok': warm['ok'], 'warm_n_scf': warm['n_scf'],
            'warm_resid2': warm['resid_second'],
            'warm_kickout': warm['kickout'],
            'warm_elapsed_s': warm['elapsed_s'],
            'cold_ok': cold['ok'] if cold else None,
            'cold_n_scf': cold['n_scf'] if cold else None,
            'cold_elapsed_s': cold['elapsed_s'] if cold else None,
        })
    return rows


def _write_accel_csv(rows, path):
    if not rows:
        return None
    keys = list(rows[0].keys())
    with open(path, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    n = len(rows)
    kick = sum(1 for r in rows if r['warm_kickout'])
    we = [r['warm_elapsed_s'] for r in rows if r['warm_elapsed_s']]
    ce = [r['cold_elapsed_s'] for r in rows if r['cold_elapsed_s']]
    print(f'accel: {n} structures, kick-out {kick}/{n}'
          + (f', warm elapsed median {sorted(we)[len(we)//2]:.1f}s'
             if we else '')
          + (f', cold elapsed median {sorted(ce)[len(ce)//2]:.1f}s'
             if ce else ''))
    return path


def hbench_run(args):
    from .sets import SetRegistry

    reg = SetRegistry(args.sets)
    s = reg.resolve(args.set)
    print(f'set {args.set}: {len(s["structures_list"])} structures, '
          f'access={s["access"]}, sha256={s["sha256"][:12]}')

    name = args.name or os.path.basename(os.path.abspath(args.model).rstrip('/'))
    fp = mf.model_fingerprint(args.model)
    print(f'model {name}: fingerprint {fp["sha256"][:12]} ({fp["n_files"]} files)')

    if s['access'] == 'once-per-model':
        prior = reg.check_scored(args.set, fp['sha256'])
        if prior and not args.force:
            raise SystemExit(
                f'REFUSED: set {args.set!r} already scored for this model on '
                f'{prior["timestamp"]} ({prior["run_dir"]}). --force overrides '
                f'(the breach is logged in the ledger).')

    pre = mf.preflight_machine(args.machine, EXPECTED_OPENMX_MD5)
    print(f'preflight: {pre}')
    if not pre['ok']:
        raise SystemExit(f'PREFLIGHT FAIL: {pre["error"]}')

    # Bookkeeping dir under the data root; param work_dir = data root itself so
    # the engine link-reuses existing references (olp/e5/e9).
    data_root = os.path.abspath(args.data_root)
    ts = time.strftime('%Y%m%d-%H%M%S')
    run_root = os.path.join(data_root, 'hbench', f'{name}-{args.set}-{ts}')
    os.makedirs(run_root, exist_ok=True)
    st_path = os.path.join(run_root, 'structures.txt')
    with open(st_path, 'w') as f:
        f.write('\n'.join(s['structures_list']) + '\n')
    param_path = os.path.join(run_root, 'param.json')
    param = render_param(name, args.model, st_path, args.track, data_root,
                         delta=getattr(args, 'delta', False))
    with open(param_path, 'w') as f:
        json.dump(param, f, indent=1)
    print(f'param.json -> {param_path} (protocol {PROTOCOL_VERSION}, '
          f'track {args.track})')

    # 1) engine
    dlazy = _dlazy_cmd(args)
    _sh([*dlazy, 'run', param_path, args.machine])

    # 2) analysis (bench resolves base from param work_dir + /restart)
    base = (os.path.join(data_root, 'restart')
            if os.path.isdir(os.path.join(data_root, 'restart')) else data_root)
    bench_cmd = [*dlazy, 'bench', param_path,
                 '--method', f'diag-{name}', '--ref', 'e9',
                 '--out', os.path.join(run_root, 'bench')]
    if args.track == 'accel':
        bench_cmd += ['--warm', f'cont-{name}', '--cold', 'e5', '--tests', 'all']
    else:
        bench_cmd += ['--tests', 'L0,L1,L2,force']
    _sh(bench_cmd)

    # 3) post-run assertions + accel metrics
    fields = {
        'protocol_version': PROTOCOL_VERSION,
        'track': args.track,
        'model': {'name': name, **{k: fp[k] for k in ('dir', 'sha256', 'n_files')}},
        'set': {'name': args.set, 'access': s['access'],
                'sha256': s['sha256'], 'n_structures': len(s['structures_list'])},
        'openmx_preflight': pre,
        'param_json': os.path.basename(param_path),
        'forced': bool(args.force and s['access'] == 'once-per-model'),
    }
    if args.track == 'accel':
        rows = _accel_summary(base, name)
        csv_path = _write_accel_csv(rows, os.path.join(run_root, 'accel_summary.csv'))
        fields['accel_csv'] = csv_path
        fields['accel_stats'] = {
            'n': len(rows),
            'kickout': sum(1 for r in rows if r['warm_kickout']),
            'warm_assert_ok': sum(1 for r in rows if r['warm_ok']),
        }
        # keep per-run assertion details out of the manifest blob, but fail loud
        bad = [r['sid'] for r in rows if not r['warm_ok']]
        if bad:
            print(f'WARNING: warm-restart assertion failed for {len(bad)} '
                  f'structures: {bad[:8]}{"..." if len(bad) > 8 else ""}')

    mf.write_manifest(os.path.join(run_root, 'manifest.json'), **fields)
    if s['access'] == 'once-per-model':
        reg.record(args.set, fp['sha256'], run_root, forced=args.force)
    print(f'hbench done -> {run_root}')
    return run_root
