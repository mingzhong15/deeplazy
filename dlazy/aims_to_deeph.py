"""Convert FHI-aims SCF output (output_rs_matrices plain) to DeepH training format.

Algorithm reference: deepx-dock v0.9.12, convert/fhi_aims/aims_to_deeph.py
https://github.com/kYangLi/DeepH-dock-aims

This is a clean reimplementation, NOT a verbatim copy. Supports only the
non-spinful, plain-text path with H / H0 / (H - H0) export. To upgrade,
diff upstream _trans_mxs_to_R_dict + _trans_R_dict_to_entries against
build_atom_pair_blocks and apply algorithmic changes only.

Input  (aims_dir/):  rs_indices.out, rs_overlap.out, rs_hamiltonian[0].out,
                     basis-indices.out, geometry.in, aims.log
Output (deeph_dir/): overlap.h5, hamiltonian.h5[, hamiltonian0.h5], POSCAR, info.json
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import h5py
import numpy as np

HARTREE_TO_EV = 27.2113845

# aims output filenames
F_RS_INDICES = "rs_indices.out"
F_RS_OVERLAP = "rs_overlap.out"
F_RS_HAMILTONIAN = "rs_hamiltonian.out"
F_RS_HAMILTONIAN0 = "rs_hamiltonian0.out"
F_BASIS_INDICES = "basis-indices.out"
F_GEOMETRY = "geometry.in"
F_AIMS_LOG = "aims.log"

# deeph output filenames
F_H5_OVERLAP = "overlap.h5"
F_H5_HAMILTONIAN = "hamiltonian.h5"
F_H5_HAMILTONIAN0 = "hamiltonian0.h5"
F_POSCAR = "POSCAR"
F_INFO = "info.json"

# matches Fortran scientific notation that lost its 'E', e.g. "-0.69-139"
_MALFORMED_SCI_RE = re.compile(r"^[+-]?\d+\.\d+[+-]\d+$")


@dataclass
class AimsData:
    """All parsed input needed to drive the conversion."""
    lattice: np.ndarray               # (3, 3) Bohr->Angstrom not applied, raw aims units
    cart_positions: np.ndarray        # (natom, 3) Cartesian, mapped to center cell
    species: list[str]                # (natom,) element symbols, sorted by species
    sort_idxs: np.ndarray             # (natom,) original -> sorted index mapping
    orbit_per_atom: list[int]         # (natom,) basis count per atom
    phase_factor: np.ndarray          # (n_orb,) +/-1 real spherical harmonic phase
    sub_idx: np.ndarray               # (n_orb, 3): (atom_idx, new_idx, sub_idx_in_atom)
    elem_orb_map: dict[str, list[int]]  # element -> list of l quantum numbers
    n_ham_size: int
    n_cells: int
    n_basis: int
    cell_indices: np.ndarray          # (n_cells, 3) R vectors
    start_idx: np.ndarray             # (n_cells, n_basis) start index in flat value array
    end_idx: np.ndarray               # (n_cells, n_basis) end index (fortran, inclusive)
    col_idx: np.ndarray               # (n_ham_size,) column basis index per nnz
    fermi_level: float                # eV, 0.0 if aims.log missing


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

def _fix_loadtxt(path: Path, dtype=np.float64) -> np.ndarray:
    """np.loadtxt that tolerates Fortran's dropped-'E' scientific notation.

    When a value is too small for the field width, Fortran writes e.g.
    '-0.69828765656-139' instead of '-0.69828765656E-139'. Such tokens
    are treated as 0.0.
    """
    try:
        return np.loadtxt(path, dtype=dtype)
    except (ValueError, SyntaxError):
        data = []
        with open(path) as f:
            for line in f:
                row = []
                for tok in line.split():
                    try:
                        row.append(float(tok))
                    except ValueError:
                        if _MALFORMED_SCI_RE.match(tok):
                            row.append(0.0)
                        else:
                            raise
                if row:
                    data.append(row)
        arr = np.array(data, dtype=dtype)
        return arr.ravel() if arr.ndim == 2 and arr.shape[1] == 1 else arr


def _read_rs_indices(path: Path):
    """Parse rs_indices.out: sparse structure of the real-space HS matrices.

    Format (line numbers are 1-based in the file):
        line 1: n_hamiltonian_matrix_size:    NNN
        line 2: n_cells_in_hamiltonian:       NNN
        line 3: n_basis:                      NNN
        "cell_index" header, then n_cells lines of 3 ints (R1 R2 R3)
        "index_hamiltonian(1,:,:)" header, then n_cells x n_basis start indices
        "index_hamiltonian(2,:,:)" header, then n_cells x n_basis end indices
        "column_index_hamiltonian" header, then n_ham_size column indices

    The last entry of each section is a sentinel (99999999 / 0) and is dropped.
    All 1-based Fortran indices are converted to 0-based Python.
    """
    with open(path) as f:
        lines = f.readlines()

    n_ham = int(lines[0].split()[1])
    n_cells = int(lines[1].split()[1])
    n_basis = int(lines[2].split()[1])

    i = 3
    if "cell_index" in lines[i]:
        i += 1
    cells = []
    for _ in range(n_cells):
        cells.append([int(x) for x in lines[i].split()])
        i += 1

    if "index_hamiltonian" in lines[i]:
        i += 1
    start_idx = np.zeros((n_cells, n_basis), dtype=int)
    for c in range(n_cells):
        parts = lines[i].split()
        for b in range(n_basis):
            start_idx[c, b] = int(parts[b])
        i += 1

    if "index_hamiltonian" in lines[i]:
        i += 1
    end_idx = np.zeros((n_cells, n_basis), dtype=int)
    for c in range(n_cells):
        parts = lines[i].split()
        for b in range(n_basis):
            end_idx[c, b] = int(parts[b])
        i += 1

    if "column_index" in lines[i]:
        i += 1
    col_idx = np.zeros(n_ham, dtype=int)
    for k in range(n_ham):
        col_idx[k] = int(lines[i].split()[0])
        i += 1

    # drop the trailing sentinel row/entry, convert to 0-based
    n_ham -= 1
    n_cells -= 1
    return (n_ham, n_cells, n_basis,
            -np.array(cells[:-1], dtype=int),   # negate: aims uses R_col, deeph uses R_row
            start_idx[:-1] - 1,                 # start 1->0 based; sentinel -1 stays -1
            end_idx[:-1],                        # end is inclusive Fortran, kept as-is
            col_idx[:-1] - 1)                    # col 1->0 based


def _read_basis(path: Path, natom: int, species: list[str],
                sort_idxs: np.ndarray):
    """Parse basis-indices.out and remap atom indices per the species sort.

    Returns:
        phase_factor: (n_orb,) +/-1 real spherical harmonic phase
                      (m > 0 and odd -> -1, else +1)
        orbit_per_atom: (natom,) basis count per atom (after sort)
        elem_orb_map: {element: [l1, l2, ...]} for info.json
        sub_idx: (n_orb, 3) per old basis index:
                 (atom_idx, new_idx, sub_idx_in_atom)
    """
    # columns: i_orb, type(str), i_atom, n, l, m  (all 1-based except n,l,m)
    btypes = np.loadtxt(path, dtype=str, usecols=(1,), skiprows=2)
    bidx = np.loadtxt(path, dtype=int, usecols=(0, 2, 3, 4, 5), skiprows=2)

    n_orb = bidx.shape[0]
    assert n_orb == bidx[-1, 0], "basis-indices.out: orbit count mismatch"
    assert bidx[:, 1].max() == natom, "basis-indices.out: atom count mismatch"

    bidx[:, 0] -= 1  # i_orb -> 0-based
    bidx[:, 1] -= 1  # i_atom -> 0-based

    # remap atom indices to match the species-sorted POSCAR order
    old2new = np.zeros(natom, dtype=int)
    old2new[sort_idxs] = np.arange(natom)
    bidx[:, 1] = old2new[bidx[:, 1]]

    # phase: -1 for m > 0 and odd, else +1
    phase = np.where(np.logical_and(bidx[:, -1] > 0, bidx[:, -1] % 2 == 1),
                     -1, 1).astype(np.float64)

    orbit_per_atom = [0] * natom
    for ao in bidx:
        orbit_per_atom[ao[1]] += 1

    # element -> list of l (one entry per radial function with l == -m, i.e.
    # the first m of each (n,l) shell, matching upstream's _elem_orb_map build)
    _per_atom_orbs: dict[int, list[str]] = {a: [] for a in range(natom)}
    for old_idx in range(n_orb):
        atom_idx, n, l, m = (bidx[old_idx, 1], bidx[old_idx, 2],
                             bidx[old_idx, 3], bidx[old_idx, 4])
        if l == -m:
            _per_atom_orbs[atom_idx].append(f"{btypes[old_idx]},{n},{l}")
    elem_orb_map: dict[str, list[int]] = {}
    for a, orbs in _per_atom_orbs.items():
        elem = species[a]
        elem_orb_map[elem] = [int(s.split(",")[2]) for s in orbs]

    # sub_idx[old_basis] = (atom_idx, new_idx, sub_idx_in_atom)
    sub_idx = np.zeros((n_orb, 3), dtype=int)
    counter = np.zeros(natom, dtype=int)
    for new_idx in range(n_orb):
        atom_idx = bidx[new_idx, 1]
        sub_idx[new_idx, 0] = atom_idx
        sub_idx[new_idx, 1] = new_idx
        sub_idx[new_idx, 2] = counter[atom_idx]
        counter[atom_idx] += 1

    return phase, orbit_per_atom, elem_orb_map, sub_idx


def _read_geometry_in(path: Path):
    """Parse geometry.in: lattice vectors + atom positions/species.

    Returns:
        lattice: (3, 3) row vectors
        cart_positions: (natom, 3) Cartesian, mapped to center cell
        species: list[str] element symbols in file order
        sort_idxs: (natom,) indices that sort species alphabetically (stable)
    """
    lattice = []
    frac_positions = []
    cart_positions = []
    species = []
    is_frac = False
    with open(path) as f:
        for line in f:
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "lattice_vector":
                lattice.append([float(parts[1]), float(parts[2]), float(parts[3])])
            elif parts[0] == "atom_frac":
                is_frac = True
                frac_positions.append([float(parts[1]), float(parts[2]), float(parts[3])])
                species.append(parts[4])
            elif parts[0] == "atom":
                cart_positions.append([float(parts[1]), float(parts[2]), float(parts[3])])
                species.append(parts[4])

    lattice = np.array(lattice, dtype=np.float64)
    natom = len(species)
    if is_frac:
        frac = np.array(frac_positions, dtype=np.float64)
        # mimic aims map_to_center_cell: frac - eps, frac - nint(frac), frac + eps
        eps = 1e-8
        frac = frac - eps
        frac = frac - np.rint(frac)
        frac = frac + eps
        cart = frac @ lattice
    else:
        cart = np.array(cart_positions, dtype=np.float64)

    # stable sort by species so POSCAR groups elements together
    sort_idxs = np.argsort(species, kind="stable")
    cart = cart[sort_idxs]
    sorted_species = [species[i] for i in sort_idxs]
    return lattice, cart, sorted_species, sort_idxs


def _read_fermi(log_path: Path) -> float:
    """Extract Fermi level from aims.log. Returns 0.0 if not found."""
    if not log_path.is_file():
        return 0.0
    with open(log_path) as f:
        for line in f:
            if "| Chemical potential (Fermi level):" in line:
                # "| Chemical potential (Fermi level):    -6.20624166 eV"
                return float(line.split(":")[-1].split()[0])
    return 0.0


# ---------------------------------------------------------------------------
# Core transform: basis-indexed sparse values -> atom-pair block HDF5 format
# ---------------------------------------------------------------------------

def build_atom_pair_blocks(
    start_idx, end_idx, col_idx, cell_indices,
    orbit_per_atom, phase_factor, matrices, n_cells, n_basis, sub_idx,
    symm=True,
):
    """Transform flat sparse HS values into DeepH atom-pair block layout.

    DeepH format (one h5 file per matrix):
        atom_pairs:      (n_pairs, 5) int32, each row [R1, R2, R3, i_atom, j_atom]
        chunk_boundaries:(n_pairs + 1,) int32, cumulative block sizes
        chunk_shapes:    (n_pairs, 2) int32, [n_rows, n_cols] of each block
        entries:         (sum(n_rows*n_cols),) float64, blocks concatenated

    The aims sparse layout iterates (cell R, basis row i): for each (R, i)
    a contiguous range [start, end] in the value array gives the non-zero
    columns j (with col_idx mapping). We redistribute these into dense
    (orbit_i x orbit_j) blocks per (R, atom_i, atom_j), apply the real
    spherical harmonic phase correction, and (if symm) fill the Hermitian
    conjugate block at (-R, atom_j, atom_i).
    """
    num_mx = len(matrices)
    # mx_R[key] = list of (orbit_i, orbit_j) dense blocks, one per input matrix
    mx_R: dict[tuple, list[np.ndarray]] = {}

    for idx_R in range(n_cells):
        nR = cell_indices[idx_R]
        for i_basis in range(n_basis):
            s = start_idx[idx_R, i_basis]
            e = end_idx[idx_R, i_basis]
            if s < 0 or e < 0 or e < s - 0.1:
                continue
            i_atom = sub_idx[i_basis, 0]
            i_sub = sub_idx[i_basis, 2]
            for k in range(s, e):
                j_basis = col_idx[k]
                j_atom = sub_idx[j_basis, 0]
                j_sub = sub_idx[j_basis, 2]
                R_key = (int(nR[0]), int(nR[1]), int(nR[2]), i_atom, j_atom)
                Rh_key = (-int(nR[0]), -int(nR[1]), -int(nR[2]), j_atom, i_atom)
                if R_key not in mx_R:
                    mx_R[R_key] = [np.zeros((orbit_per_atom[i_atom],
                                             orbit_per_atom[j_atom]),
                                            dtype=matrices[m].dtype)
                                   for m in range(num_mx)]
                if symm and Rh_key not in mx_R:
                    mx_R[Rh_key] = [np.zeros((orbit_per_atom[j_atom],
                                              orbit_per_atom[i_atom]),
                                             dtype=matrices[m].dtype)
                                    for m in range(num_mx)]
                ph = phase_factor[i_basis] * phase_factor[j_basis]
                for m in range(num_mx):
                    val = matrices[m][k] * ph
                    mx_R[R_key][m][i_sub, j_sub] = val
                    if symm:
                        dst = mx_R[Rh_key][m][j_sub, i_sub]
                        if abs(dst) <= 1e-10:
                            mx_R[Rh_key][m][j_sub, i_sub] = val
                        else:
                            assert abs(dst - val) < 1e-6, \
                                f"Hermitian check failed at R={nR}, pair=({i_atom},{j_atom}), orb=({i_basis},{j_basis})"

    # flatten into HDF5 layout
    n_pairs = len(mx_R)
    atom_pairs = np.zeros((n_pairs, 5), dtype=np.int32)
    chunk_boundaries = np.zeros(n_pairs + 1, dtype=np.int32)
    chunk_shapes = np.zeros((n_pairs, 2), dtype=np.int32)
    per_mx_entries = [[] for _ in range(num_mx)]

    for i, (key, blocks) in enumerate(mx_R.items()):
        atom_pairs[i] = key
        n_rows, n_cols = blocks[0].shape
        chunk_shapes[i] = (n_rows, n_cols)
        chunk_boundaries[i + 1] = chunk_boundaries[i] + n_rows * n_cols
        for m in range(num_mx):
            per_mx_entries[m].append(blocks[m].flatten())

    entries_list = [np.concatenate(e) if e else np.array([], dtype=np.float64)
                    for e in per_mx_entries]
    return atom_pairs, chunk_boundaries, chunk_shapes, entries_list


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

def _write_h5(path: Path, atom_pairs, chunk_boundaries, chunk_shapes, entries):
    with h5py.File(path, "w") as f:
        f.create_dataset("atom_pairs", data=atom_pairs, dtype="i4")
        f.create_dataset("chunk_boundaries", data=chunk_boundaries, dtype="i4")
        f.create_dataset("chunk_shapes", data=chunk_shapes, dtype="i4")
        f.create_dataset("entries", data=entries)


def _write_poscar(path: Path, data: AimsData):
    from collections import Counter
    counts = Counter(data.species)
    lines = ["POSCAR generated by dlazy\n", "1.0\n"]
    for row in data.lattice:
        lines.append("  " + " ".join(map(str, row)) + "\n")
    lines.append(" ".join(counts.keys()) + "\n")
    lines.append(" ".join(map(str, counts.values())) + "\n")
    lines.append("Cartesian\n")
    for p in data.cart_positions:
        lines.append("  " + " ".join(f"{x:.16f}" for x in p) + "\n")
    path.write_text("".join(lines))


def _write_info_json(path: Path, data: AimsData, total_occ_num: int):
    info = {
        "atoms_quantity": int(len(data.species)),
        "occupation": int(total_occ_num),
        "orbits_quantity": int(data.n_basis),
        "orthogonal_basis": False,
        "spinful": False,
        "fermi_energy_eV": float(data.fermi_level),
        "elements_orbital_map": data.elem_orb_map,
    }
    path.write_text(json.dumps(info))


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

# element symbol -> atomic number (covers elements commonly used in metals)
_Z = {"H":1,"He":2,"Li":3,"Be":4,"B":5,"C":6,"N":7,"O":8,"F":9,"Ne":10,
      "Na":11,"Mg":12,"Al":13,"Si":14,"P":15,"S":16,"Cl":17,"Ar":18,
      "K":19,"Ca":20,"Sc":21,"Ti":22,"V":23,"Cr":24,"Mn":25,"Fe":26,"Co":27,
      "Ni":28,"Cu":29,"Zn":30,"Ga":31,"Ge":32,"As":33,"Se":34,"Br":35,"Kr":36,
      "Rb":37,"Sr":38,"Y":39,"Zr":40,"Nb":41,"Mo":42,"Tc":43,"Ru":44,"Rh":45,
      "Pd":46,"Ag":47,"Cd":48,"In":49,"Sn":50,"Sb":51,"Te":52,"I":53,"Xe":54,
      "Cs":55,"Ba":56,"La":57,"Hf":72,"Ta":73,"W":74,"Re":75,"Os":76,"Ir":77,
      "Pt":78,"Au":79,"Hg":80,"Tl":81,"Pb":82,"Bi":83}


def convert_one(aims_dir, deeph_dir, *, export_h0=True, minus_h0=False):
    """Convert one FHI-aims SCF result to DeepH training format.

    Args:
        aims_dir: directory containing rs_*.out, basis-indices.out, geometry.in
        deeph_dir: target directory for overlap.h5 / hamiltonian.h5 / ...
        export_h0: also write hamiltonian0.h5 (the free-atom H0)
        minus_h0: subtract H0 from H (writes H - H0 into hamiltonian.h5)
                   implies export_h0 is read from the same rs_hamiltonian0.out
    """
    aims_dir = Path(aims_dir)
    deeph_dir = Path(deeph_dir)
    deeph_dir.mkdir(parents=True, exist_ok=True)

    # --- parse structure + basis + sparse indices ---
    lattice, cart, species, sort_idxs = _read_geometry_in(aims_dir / F_GEOMETRY)
    total_occ = sum(_Z[s] for s in species)
    phase, orbit_per_atom, elem_orb_map, sub_idx = _read_basis(
        aims_dir / F_BASIS_INDICES, len(species), species, sort_idxs)
    n_ham, n_cells, n_basis, cells, start_idx, end_idx, col_idx = _read_rs_indices(
        aims_dir / F_RS_INDICES)
    fermi = _read_fermi(aims_dir / F_AIMS_LOG)

    data = AimsData(
        lattice=lattice, cart_positions=cart, species=species, sort_idxs=sort_idxs,
        orbit_per_atom=orbit_per_atom, phase_factor=phase, sub_idx=sub_idx,
        elem_orb_map=elem_orb_map, n_ham_size=n_ham, n_cells=n_cells, n_basis=n_basis,
        cell_indices=cells, start_idx=start_idx, end_idx=end_idx, col_idx=col_idx,
        fermi_level=fermi,
    )

    # --- read matrix values ---
    overlap = _fix_loadtxt(aims_dir / F_RS_OVERLAP, np.float64)
    if overlap.shape[0] == n_ham + 1:
        overlap = overlap[:-1]
    hamiltonian = _fix_loadtxt(aims_dir / F_RS_HAMILTONIAN, np.float64) * HARTREE_TO_EV
    if hamiltonian.shape[0] == n_ham + 1:
        hamiltonian = hamiltonian[:-1]

    matrices = [overlap, hamiltonian]
    if export_h0 or minus_h0:
        ham0 = _fix_loadtxt(aims_dir / F_RS_HAMILTONIAN0, np.float64) * HARTREE_TO_EV
        if ham0.shape[0] == n_ham + 1:
            ham0 = ham0[:-1]
        if minus_h0:
            matrices[1] = hamiltonian - ham0   # H -> H - H0
        if export_h0:
            matrices.append(ham0)              # raw H0

    # --- transform to atom-pair block layout ---
    ap, cb, cs, entries = build_atom_pair_blocks(
        start_idx, end_idx, col_idx, cells, orbit_per_atom, phase,
        matrices, n_cells, n_basis, sub_idx)

    # --- write outputs ---
    _write_h5(deeph_dir / F_H5_OVERLAP, ap, cb, cs, entries[0])
    _write_h5(deeph_dir / F_H5_HAMILTONIAN, ap, cb, cs, entries[1])
    if export_h0:
        _write_h5(deeph_dir / F_H5_HAMILTONIAN0, ap, cb, cs, entries[2])
    _write_poscar(deeph_dir / F_POSCAR, data)
    _write_info_json(deeph_dir / F_INFO, data, total_occ)
