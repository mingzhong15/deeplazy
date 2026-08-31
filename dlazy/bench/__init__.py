"""dlazy.bench — read-only benchmark analysis of engine outputs (L0–L4 + forces).

Given a model's engine run directory (a `diag`-style step produced by
`dlazy run`) and a reference run (`e9`-style), compute all benchmark levels
and emit a model card. Never submits jobs; pure analysis of h5/out/md files.

Levels:
  L0  physical legality        NaN / Hermiticity / kappa(S) / Tr(PS)
  L1  operator fidelity        gauge-corrected block MAE vs reference
  L2  spectral/state fidelity  occupied-projector distance, Fermi-window EV MAE
  L3  fixed-point residual     one-step rebuild defect r_P / r_H / r_comm
  L4  SCF time-to-solution     warm vs cold iteration counts + timing
  F   forces                   RMSE vs reference
"""
from .levels import (run_bench, load_sparse, k_matrix, infer_orbitals,
                     gauge_correct, deeph_mask, herm_max)
from .report import build_model_card

__all__ = ["run_bench", "build_model_card", "load_sparse", "k_matrix",
           "infer_orbitals", "gauge_correct", "deeph_mask", "herm_max"]
