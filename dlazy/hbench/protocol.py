"""Frozen HBench protocol templates.

PROTOCOL_VERSION must bump whenever ANY step parameter here changes; each
version maps to a SPEC.md revision (plan-acc-dft.md §17.5 governance).

Derived from the cluster param.json (verified 2026-08-28) plus the P1 tuned
warm recipe. Users do not author param.json for hbench runs — this module is
the single source of truth.
"""
import copy

PROTOCOL_VERSION = 'hbench-1.3'

# Tuned warm-continuation recipe (plan-acc-dft.md §15.1): zero median cost,
# minimal kick-out tail (P1a: only combo with zero avoidable kick-outs).
# Pending P5 confirmation; changing this = protocol bump, never a silent edit.
WARM_RECIPE = {
    'init_mixing_weight': 0.1,
    'startpulay': 0,
    'mixing_history': 30,
}

# openmx-deeph binary (Aug 25 build, Scheme E default-on). Preflight asserts
# machine.json fp.executable md5 matches; mismatch aborts the run — the Jul6 →
# Aug25 binary difference alone moved 0096 from 21 → 4 iterations (5.2x), so
# no acceleration number is trustworthy without this pin.
EXPECTED_OPENMX_MD5 = 'b0b00bada1b86060bed4739cdb580dea'  # rebuilt 8-31 14:51: +scf.HPredDelta (default Off), GaugeAlignEDM present

_OPENMX_DEFAULTS = {
    'calc_type': 'restart',
    'max_iter': 200,
    'mixing_type': 'RMM-DIISH',
    'startpulay': 99,
    'mixing_history': 30,
    'init_mixing_weight': 0.3,
    'max_mixing_weight': 0.8,
    'detailed_output': True,
    'step_output': ['h', 'eigen', 'dm', 'rho'],
    'step1_mix_h': False,
}


def fidelity_steps(name, model, delta=False):
    """Fidelity track: olp (reused if present), infer, 1-step diag (Scheme E).

    delta=True: the model predicts dH = H - H0 (Harris H from atomic density);
    diag renders scf.HPredDelta On so OpenMX reconstructs H = H0 + dH before
    diagonalization.  The reconstruction lands in the Harris gauge by
    construction; Scheme E removes the residual exactly.  Requires the
    HPredDelta-capable binary (md5 pin covers this).
    """
    diag = {'name': f'diag-{name}', 'type': 'scf-restart', 'scf_criterion': 1e-06,
            'max_iter': 1, 'step1_mix_h': True, 'gauge_align_edm': True,
            'startpulay': 3, 'mixing_history': 30, 'init_from': 'deeph'}
    if delta:
        diag['h_pred_delta'] = True
    return [
        {'name': 'olp', 'type': 'olp'},
        {'name': f'infer-{name}', 'type': 'deeph', 'model': model},
        diag,
    ]


def accel_steps(name, model, delta=False):
    """Accel track: fidelity + tuned warm continuation (e6→e9) + cold e5.

    The cold step is named 'e5' with the exact baseline config so the engine
    link-reuses an existing e5 when present (its binary provenance is recorded
    in the manifest; P5 regenerates cold baselines under the current binary).
    """
    steps = fidelity_steps(name, model, delta)
    steps += [
        {'name': f'cont-{name}', 'type': 'scf-restart', 'scf_criterion': 1e-06,
         **copy.deepcopy(WARM_RECIPE), 'init_from': 'prev'},
        {'name': f'cont-{name}-e9', 'type': 'scf-restart', 'scf_criterion': 1e-09,
         **copy.deepcopy(WARM_RECIPE), 'init_from': 'prev'},
        # v1.2: cold baseline MUST mirror warm params + criterion (1e-6 Ha/atom)
        # — the old e5 step (1e-5 criterion, w0.3/SP6) overstated speedup and
        # mixed two protocols in one comparison.
        {'name': 'cold-e6', 'type': 'scf-restart', 'scf_criterion': 1e-06,
         'startpulay': 0, 'mixing_history': 30, 'init_mixing_weight': 0.1,
         'init_from': 'none'},
    ]
    return steps


TRACKS = {'fidelity': fidelity_steps, 'accel': accel_steps}


def render_param(name, model, structures, track, work_dir, delta=False):
    """Render a param.json dict for one (model, set, track).

    work_dir must be the ENGINE data root whose restart/ subdir holds the
    reference method dirs (olp / e5 / e9) — that is what makes the engine
    link-reuse references instead of regenerating them.
    """
    if track not in TRACKS:
        raise ValueError(f'unknown track {track!r}; choose from {sorted(TRACKS)}')
    return {
        'name': f'hbench_{name}_{track}',
        'protocol_version': PROTOCOL_VERSION,   # informational; engine ignores
        'structures': structures,
        'work_dir': work_dir,
        'openmx': copy.deepcopy(_OPENMX_DEFAULTS),
        'steps': TRACKS[track](name, model, delta),
    }
