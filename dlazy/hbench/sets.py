"""Test-set registry + one-shot scoring ledger.

sets.json schema (path relative to the registry file, or an inline list):

    {
      "diag8":  {"structures": [".../Al_360K_0046.vasp", ...], "access": "open"},
      "diag49": {"structures": ".../structures-360K-ext.txt", "access": "open"},
      "hidden_v1": {"structures": ".../hidden_v1/structures.txt",
                    "access": "once-per-model"}
    }

The ledger (hbench_ledger.json) records every scored (set, model) pair.
Sets marked once-per-model refuse a second run for the same model
fingerprint — SPEC §5 hidden-set discipline, machine-enforced.
"""
import hashlib
import json
import os
import time


def structures_digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


class SetRegistry:
    def __init__(self, registry_path, ledger_path=None):
        self.path = os.path.abspath(registry_path)
        with open(self.path) as f:
            self.sets = json.load(f)
        self.ledger_path = (os.path.abspath(ledger_path) if ledger_path
                            else os.path.join(os.path.dirname(self.path),
                                              'hbench_ledger.json'))
        self.ledger = []
        if os.path.exists(self.ledger_path):
            with open(self.ledger_path) as f:
                self.ledger = json.load(f)

    def resolve(self, name):
        """Return set descriptor with resolved structures list (+ sha256)."""
        if name not in self.sets:
            raise KeyError(f'set {name!r} not in {self.path}; '
                           f'known: {sorted(self.sets)}')
        s = dict(self.sets[name])
        st = s['structures']
        if isinstance(st, list):
            s['structures_list'] = list(st)
            s['sha256'] = hashlib.sha256(
                '\n'.join(st).encode()).hexdigest()
        else:
            if not os.path.isabs(st):
                st = os.path.normpath(
                    os.path.join(os.path.dirname(self.path), st))
            s['structures'] = st
            s['sha256'] = structures_digest(st)
            with open(st) as f:
                s['structures_list'] = [l.strip() for l in f if l.strip()]
        s.setdefault('access', 'open')
        if s['access'] not in ('open', 'once-per-model'):
            raise ValueError(f'set {name!r}: bad access {s["access"]!r}')
        return s

    def check_scored(self, name, model_fingerprint):
        """Prior ledger entry for this (set, model), else None."""
        for e in self.ledger:
            if e['set'] == name and e['model_fingerprint'] == model_fingerprint:
                return e
        return None

    def record(self, name, model_fingerprint, run_dir, forced=False):
        entry = {'set': name, 'model_fingerprint': model_fingerprint,
                 'run_dir': run_dir, 'forced': forced,
                 'timestamp': time.strftime('%Y-%m-%d %H:%M:%S')}
        self.ledger.append(entry)
        d = os.path.dirname(self.ledger_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(self.ledger_path, 'w') as f:
            json.dump(self.ledger, f, indent=1)
        return entry
