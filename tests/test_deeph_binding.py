"""Tests for the infer->scf deeph_dir binding fix (shared-outputs guard).

Regression test for the 2026-07-14 mix-up: two infer steps (different models)
sharing work_dir/inference/outputs; the diag step of model B must bind to
model B's inference, not to the latest directory.
"""
import json
import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

# dpdispatcher only exists on the cluster; stub it for local unit tests
# (SCFStep imports Task at module level; config imports Machine/Resources;
# these tests never build tasks or machines).
if 'dpdispatcher' not in sys.modules:
    try:
        import dpdispatcher  # noqa: F401
    except ImportError:
        _stub = types.ModuleType('dpdispatcher')

        class _Task:  # minimal placeholder
            def __init__(self, *a, **k):
                pass

        class _Machine:
            @classmethod
            def load_from_dict(cls, d):
                return cls()

        class _Resources:
            def __init__(self, *a, **k):
                pass

        _stub.Task = _Task
        _stub.Machine = _Machine
        _stub.Resources = _Resources
        sys.modules['dpdispatcher'] = _stub

from dlazy.steps.scf import SCFStep


def _make_step(base, work_dir, name, steps, deeph_step=None, ctx=None):
    defn = {"name": name, "type": "scf-restart", "init_from": "deeph"}
    if deeph_step:
        defn["deeph_step"] = deeph_step
    param = {"_base": str(base), "work_dir": str(work_dir), "steps": steps,
             "structures": "structures.txt"}
    return SCFStep(defn, param, {}, ctx or {})


def test_convention_binding_prefers_matching_infer_record(tmp_path):
    # record: infer-eagle has its own deeph_dir; a NEWER dir exists in outputs
    work = tmp_path / "wd"
    eagle_out = tmp_path / "eagle_out"
    newer_out = tmp_path / "shared_outputs" / "2026-08-25_00-00-00"
    eagle_out.mkdir()
    newer_out.mkdir(parents=True)
    record = {"infer-eagle": {"deeph_dir": str(eagle_out), "phase": "02.collected"}}
    (tmp_path / "record.dlazy").write_text(json.dumps(record))
    steps = [{"name": "infer-alba", "type": "deeph"},
             {"name": "infer-eagle", "type": "deeph"},
             {"name": "diag-eagle", "type": "scf-restart"}]
    step = _make_step(tmp_path, work, "diag-eagle", steps)
    # monkeypatch find_latest to return the newer (wrong) dir
    from dlazy.steps import scf as scf_mod
    from dlazy import config
    orig = config.find_latest_deeph_dir
    config.find_latest_deeph_dir = lambda c: str(newer_out)
    try:
        got = step._resolve_deeph_dir()
    finally:
        config.find_latest_deeph_dir = orig
    assert got == str(eagle_out)


def test_explicit_deeph_step_binding(tmp_path):
    work = tmp_path / "wd"
    bound_out = tmp_path / "bound"
    bound_out.mkdir()
    record = {"infer-custom": {"deeph_dir": str(bound_out)}}
    (tmp_path / "record.dlazy").write_text(json.dumps(record))
    steps = [{"name": "infer-custom", "type": "deeph"},
             {"name": "diag-x", "type": "scf-restart"}]
    step = _make_step(tmp_path, work, "diag-x", steps, deeph_step="infer-custom")
    assert step._resolve_deeph_dir() == str(bound_out)


def test_fallback_warns_with_multiple_infer_steps(tmp_path, capsys):
    work = tmp_path / "wd"
    out = tmp_path / "wd" / "inference" / "outputs" / "2026-01-01_00-00-00" / "dft"
    out.mkdir(parents=True)
    steps = [{"name": "infer-a", "type": "deeph"},
             {"name": "infer-b", "type": "deeph"},
             {"name": "diag-z", "type": "scf-restart"}]
    # no diag-<X> convention match (diag-z has no infer-z)
    step = _make_step(tmp_path, work, "diag-z", steps)
    got = step._resolve_deeph_dir()
    assert got == str(out)
    err = capsys.readouterr().out
    assert "WARNING" in err and "infer steps share" in err


def test_ctx_takes_priority_in_session(tmp_path):
    work = tmp_path / "wd"
    ctx_out = tmp_path / "ctx_out"
    ctx_out.mkdir()
    record = {"infer-eagle": {"deeph_dir": str(ctx_out)}}
    (tmp_path / "record.dlazy").write_text(json.dumps(record))
    steps = [{"name": "infer-eagle", "type": "deeph"},
             {"name": "diag-eagle", "type": "scf-restart"}]
    # record binding is MORE specific than same-session ctx (which may point
    # at a different infer step); convention binding must win
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    step = _make_step(tmp_path, work, "diag-eagle", steps, ctx={"_deeph_dir": str(session_dir)})
    assert step._resolve_deeph_dir() == str(ctx_out)
