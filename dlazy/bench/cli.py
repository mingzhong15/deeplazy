"""`dlazy bench` subcommand: CLI wiring + param.json resolution."""
import os
import json

VALID_TESTS = ('L0', 'L1', 'L2', 'L3', 'L4', 'force')


def add_parser(sub):
    b = sub.add_parser("bench", help="Benchmark a model's engine outputs "
                                      "(L0-L4 + forces, read-only analysis)")
    b.add_argument("param", help="param.json (work_dir resolution)")
    b.add_argument("--base", default=None,
                   help="Override run root containing <method>/<sid>/ dirs "
                        "(default: param work_dir, or work_dir/restart if that's "
                        "where method dirs live)")
    b.add_argument("--method", default="diag",
                   help="Method dir of the model under test (has hamiltonian_pred.h5)")
    b.add_argument("--ref", default="e9", help="Reference method dir")
    b.add_argument("--warm", default=None,
                   help="Warm SCF continuation dir (enables L3/L4)")
    b.add_argument("--cold", default=None,
                   help="Cold SCF baseline dir (enables L4)")
    b.add_argument("--tests", default="all",
                   help=f"Comma list from {VALID_TESTS}, or 'all'")
    b.add_argument("--n-occ", type=int, default=None,
                   help="Occupied bands per spin (default: infer from Tr(PS))")
    b.add_argument("--sids", default="all",
                   help="'all' or comma-separated structure ids")
    b.add_argument("--out", default=None,
                   help="Output dir (default: <base>/bench/<method>)")
    return b


def _resolve_base(param_path, args_base):
    if args_base:
        return args_base
    with open(param_path) as f:
        p = json.load(f)
    wd = p.get('work_dir', '.')
    if not os.path.isabs(wd):
        wd = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(param_path)), wd))
    if not os.path.isdir(os.path.join(wd, 'restart')):
        return wd
    return os.path.join(wd, 'restart')


def run_cli(args):
    from .levels import run_bench
    base = _resolve_base(args.param, args.base)
    tests = list(VALID_TESTS) if args.tests == 'all' else [
        t.strip() for t in args.tests.split(',') if t.strip()]
    if 'L3' in tests and not args.warm:
        tests.remove('L3')
        print("note: L3 disabled (no --warm given)")
    if 'L4' in tests and not (args.warm and args.cold):
        tests.remove('L4')
        print("note: L4 disabled (need both --warm and --cold)")
    sids = None
    if args.sids != 'all':
        sids = [s.strip() for s in args.sids.split(',') if s.strip()]
    out = args.out or os.path.join(base, 'bench', args.method)
    print(f"bench: base={base} method={args.method} ref={args.ref} "
          f"tests={','.join(tests)} -> {out}")
    rows, meta = run_bench(base=base, model=args.method, ref=args.ref,
                           warm=args.warm, cold=args.cold, tests=tests,
                           n_occ=args.n_occ, sids=sids, out=out)
    from .report import build_model_card
    print(build_model_card(rows, meta))
    print('wrote', out)
