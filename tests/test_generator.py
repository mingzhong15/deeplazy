"""Render tests for OpenMXGenerator openmx-deeph force keyword options.

Covers the additive options introduced for DeepH force pipelines:
gauge_align_edm, force_component, hs_fileout, kgrid.
"""
from pathlib import Path

import pytest

from dlazy.generator import OpenMXGenerator

# 2-atom hexagonal C cell (graphene-like, small vacuum) — parses cleanly
# with the standard_nof_s element table.
POSCAR = """title
1.0
    2.46 0.0 0.0
    -1.23 2.130 0.0
    0.0 0.0 15.0
C
2
Cartesian
    0.0 0.0 0.0
    1.23 0.71 0.0
"""


@pytest.fixture()
def poscar(tmp_path):
    p = tmp_path / "POSCAR"
    p.write_text(POSCAR)
    return p


@pytest.fixture()
def gen():
    return OpenMXGenerator(data_path="/nonexistent/DFT_DATA19")


def _render(gen, poscar, tmp_path, **kw):
    out = tmp_path / "out"
    gen.generate(str(poscar), output_dir=str(out), **kw)
    return (out / "openmx_in.dat").read_text()


def test_default_render_has_no_force_keywords(gen, poscar, tmp_path):
    text = _render(gen, poscar, tmp_path)
    assert "scf.GaugeAlignEDM" not in text
    assert "scf.ForceComponent" not in text
    assert "HS.fileout            On" in text  # template default preserved


def test_gauge_and_force_component_render(gen, poscar, tmp_path):
    text = _render(gen, poscar, tmp_path, gauge_align_edm=True,
                   force_component=True)
    assert "scf.GaugeAlignEDM     On" in text
    assert "scf.ForceComponent     On" in text


def test_hs_fileout_off(gen, poscar, tmp_path):
    text = _render(gen, poscar, tmp_path, hs_fileout=False)
    assert "HS.fileout            Off" in text


def test_kgrid_override(gen, poscar, tmp_path):
    text = _render(gen, poscar, tmp_path, kgrid=[9, 9, 1])
    assert "scf.Kgrid" in text
    line = [l for l in text.splitlines() if "scf.Kgrid" in l][0]
    parts = line.split()
    assert parts[1:4] == ["9", "9", "1"]


def test_kgrid_default_uses_auto_mesh(gen, poscar, tmp_path):
    text = _render(gen, poscar, tmp_path)
    line = [l for l in text.splitlines() if "scf.Kgrid" in l][0]
    parts = line.split()
    assert len(parts[1:4]) == 3
    assert all(p.isdigit() and int(p) >= 1 for p in parts[1:4])
