"""dlazy hbench — frozen HBench protocol runner: test set + model → model card.

Thin orchestration layer on top of existing dlazy machinery:
  - protocol.py  owns the frozen step templates (versioned, SPEC-linked)
  - sets.py      owns the test-set registry + one-shot scoring ledger
  - manifest.py  owns provenance + post-run assertions
  - run.py       glues: render param.json → `dlazy run` → `dlazy bench` → manifest

No engine code is duplicated or modified. Deploy target: dlazy/hbench/ in the
deeplazy repo (one import hook in __main__.py).
"""
from .protocol import PROTOCOL_VERSION, render_param, WARM_RECIPE

__all__ = ["PROTOCOL_VERSION", "render_param", "WARM_RECIPE"]
