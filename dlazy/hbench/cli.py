"""`dlazy hbench` CLI wiring (drop-in: dlazy/hbench/cli.py)."""


def add_parser(sub):
    h = sub.add_parser('hbench',
                       help='Frozen HBench protocol: test set + model → model card')
    hs = h.add_subparsers(dest='hbench_cmd', required=True)

    r = hs.add_parser('run', help='Run one model on one test set')
    r.add_argument('--set', required=True, help='set name from sets.json')
    r.add_argument('--model', required=True,
                   help='deepx model dir (with params/*.pytree)')
    r.add_argument('--name', default=None,
                   help='short model tag (default: model dir basename)')
    r.add_argument('--track', default='fidelity',
                   choices=['fidelity', 'accel'],
                   help='fidelity: L0-L2+force vs e9; accel: + tuned warm '
                        'continuation, cold baseline, speedup table')
    r.add_argument('--sets', default='sets.json', help='set registry path')
    r.add_argument('--machine', default='machine.json',
                   help='machine.json for dlazy run')
    r.add_argument('--data-root', default='.',
                   help='engine work_dir whose restart/ holds refs (olp/e5/e9)')
    r.add_argument('--dlazy', default=None,
                   help='dlazy executable (default: $PATH, then python -m dlazy)')
    r.add_argument('--force', action='store_true',
                   help='override once-per-model guard (breach is logged)')
    r.add_argument('--delta', action='store_true',
                   help='H-H0 delta model: input h5 holds dH=H-H0 '
                        '(diag renders scf.HPredDelta On; needs protocol 1.3+)')

    l = hs.add_parser('sets', help='List registered test sets')
    l.add_argument('--sets', default='sets.json')
    return h


def run_cli(args):
    from .run import hbench_run, list_sets
    if getattr(args, 'hbench_cmd', None) == 'sets':
        list_sets(args)
    else:
        hbench_run(args)
