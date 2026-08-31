import json
import os
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from pymatgen.core.periodic_table import Element

from .generator import ParsePoscar


_PARAM_MAP = {
    "occupation_type": "OCCUPATION_TYPE",
    "mixer": "MIXER",
    "n_max_pulay": "MAX_PULAY",
    "charge_mix_param": "CHARGE_MIX_PARAM",
    "sc_accuracy_eev": "SC_ACC_EEV",
    "sc_accuracy_etot": "SC_ACC_ETOT",
    "sc_accuracy_rho": "SC_ACC_RHO",
    "sc_iter_limit": "SC_ITER_LIMIT",
    "relativistic": "RELATIVISTIC",
    "basis_threshold": "BASIS_THRESHOLD",
    "override_kgrid_checks": "OVERRIDE_KGRID_CHECKS",
    "hf_coulomb_threshold": "HF_COULOMB_THRESHOLD",
    "hf_screening_threshold": "HF_SCREENING_THRESHOLD",
}


class _GenAimsGeometry:
    def __init__(self, output_geometry="geometry.in", frac_lattice=None,
                 element_list=None, element_pos=None, cluster=False):
        self.output_geometry = output_geometry
        self.frac_lattice = frac_lattice if frac_lattice is not None else []
        self.element_list = element_list if element_list is not None else []
        self.element_pos = element_pos if element_pos is not None else []
        self.cluster = cluster

    def write(self):
        lines = []
        if not self.cluster:
            for vector in self.frac_lattice:
                lines.append("lattice_vector    " + "    ".join(f"{v:.8f}" for v in vector))
            tag = "atom_frac"
        else:
            import numpy as np
            cart_pos = (np.array(self.element_pos) @ np.array(self.frac_lattice)).tolist()
            self.element_pos = cart_pos
            tag = "atom"
        for i, elem in enumerate(self.element_list):
            pos = self.element_pos[i]
            lines.append(f"{tag}     " + "    ".join(f"{c:.8f}" for c in pos) + " " + elem)
        lines.append("")
        with open(self.output_geometry, "w") as f:
            f.write("\n".join(lines))


class _GenAimsKpoints:
    def __init__(self, poscar_content=""):
        self._structure = ParsePoscar(poscar_content)
        self._kpoints = None

    def auto_grid(self, kmesh_density):
        lattice = self._structure.get_lattice()
        return (round(kmesh_density / (2 * lattice.a)) * 2 + 1,
                round(kmesh_density / (2 * lattice.b)) * 2 + 1,
                round(kmesh_density / (2 * lattice.c)) * 2 + 1)

    def auto_mp(self, kmesh_density):
        kpt = self.auto_grid(kmesh_density)
        self._kpoints = dict(kpts=kpt)
        return self._kpoints

    def out(self):
        if self._kpoints is None:
            raise ValueError("Please generate kpoints first!")
        return self._kpoints


class AimsGenerator:
    """Generate FHI-aims input files (control.in + geometry.in) from a POSCAR.

    Adapted from the aims-calc project, ported to deeplazy conventions.
    Reads basis-set presets from static/aims_element_conf.json and renders
    control.in via static/aims_templ.j2. Species defaults (basis function
    definitions) are appended to control.in from the species_defaults_root.
    """

    def __init__(self, species_defaults_root, element_conf=None,
                 niggli=False, prim=False):
        self.species_defaults_root = Path(species_defaults_root)
        self.poscar_conf = {"niggli": niggli, "prim": prim}
        self._script_dir = Path(__file__).parent / "static"

        if element_conf is None:
            element_conf = self._script_dir / "aims_element_conf.json"
        with open(element_conf) as f:
            self._element_conf = json.load(f)

        self._template_dir = str(self._script_dir)
        self._template_file = "aims_templ.j2"

    @property
    def valid_basis_sets(self):
        return list(self._element_conf.keys())

    def _get_preset(self, basis_set):
        if basis_set not in self._element_conf:
            raise ValueError(
                f"Unknown basis_set '{basis_set}'. "
                f"Valid: {self.valid_basis_sets}"
            )
        return self._element_conf[basis_set]

    def _get_basis_species_dir(self, basis_set):
        preset = self._get_preset(basis_set)
        return self.species_defaults_root / preset["species_root"]

    def _get_k_grid(self, poscar_content, dimensionality, k_grid_density):
        kpts = _GenAimsKpoints(poscar_content)
        if dimensionality == 0:
            return "   1   1   1"
        kpts.auto_mp(k_grid_density)
        kgrid = kpts.out()
        kx, ky, kz = kgrid["kpts"]
        if dimensionality == 2:
            kz = 1
        return f"{kx:4d} {ky:4d} {kz:4d}"

    @staticmethod
    def _get_basis_file_name(element_symbol):
        element = Element(element_symbol)
        z = element.Z
        z_str = f"{z:02d}" if z <= 9 else str(z)
        return f"{z_str}_{element_symbol}_default"

    def generate(self, poscar_path, output_dir,
                 basis_set="tight_no_fg",
                 functional="PBE",
                 dimensionality=3,
                 band_output=False,
                 restart_mode=None,
                 output="rs_matrices",
                 template=None,
                 scf_params=None):
        functional = functional.upper()
        if functional not in ("PBE", "HSE"):
            raise ValueError(f"functional must be 'PBE' or 'HSE', got '{functional}'")

        preset = self._get_preset(basis_set)
        scf_preset = preset["scf"][functional.lower()]
        k_grid_density = preset["k_grid_density"]

        with open(poscar_path) as f:
            poscar_content = f.read()

        parser = ParsePoscar(poscar_content)
        info = parser.get_info(**self.poscar_conf)
        element_list = info["elements"]
        element_num = info["elements_num"]
        frac_pos = info["frac_pos"]
        lattice = info["lattice"]
        regular_poscar = info["poscar_spec"]

        expanded_elements = []
        if len(element_list) != len(element_num):
            # elements may be a per-atom repeated list (pymatgen composition order)
            uniq = []
            for e in element_list:
                if not uniq or uniq[-1] != e:
                    uniq.append(e)
            if len(uniq) == len(element_num):
                element_list = uniq
        for elem, count in zip(element_list, element_num):
            expanded_elements.extend([elem] * count)

        kgrid_str = self._get_k_grid(regular_poscar, dimensionality, k_grid_density)

        os.makedirs(output_dir, exist_ok=True)

        geometry_in = os.path.join(output_dir, "geometry.in")
        gen_geom = _GenAimsGeometry(
            output_geometry=geometry_in,
            frac_lattice=lattice,
            element_list=expanded_elements,
            element_pos=frac_pos,
            cluster=(dimensionality == 0),
        )
        gen_geom.write()

        params = {
            "FUNCTIONAL": functional,
            "RELATIVISTIC": scf_preset["relativistic"],
            "PERIODIC": dimensionality != 0,
            "KGRID": kgrid_str,
            "BASIS_THRESHOLD": scf_preset["basis_threshold"],
            "OVERRIDE_KGRID_CHECKS": str(scf_preset["override_kgrid_checks"]).lower(),
            "PERIODIC_HF": scf_preset.get("periodic_hf", False),
            "HF_COULOMB_THRESHOLD": scf_preset.get("hf_coulomb_threshold", "1e-06"),
            "HF_SCREENING_THRESHOLD": scf_preset.get("hf_screening_threshold", "1e-06"),
            "OCCUPATION_TYPE": scf_preset["occupation_type"],
            "MIXER": scf_preset["mixer"],
            "MAX_PULAY": scf_preset["n_max_pulay"],
            "CHARGE_MIX_PARAM": scf_preset["charge_mix_param"],
            "SC_ACC_EEV": scf_preset["sc_accuracy_eev"],
            "SC_ACC_ETOT": scf_preset["sc_accuracy_etot"],
            "SC_ACC_RHO": scf_preset["sc_accuracy_rho"],
            "SC_ITER_LIMIT": scf_preset["sc_iter_limit"],
            "RESTART_MODE": restart_mode,
            "OUTPUT": output,
            "OUTPUT_PREFIX": "h_s_matrices",
        }
        if scf_params:
            for k, v in scf_params.items():
                key = _PARAM_MAP.get(k, k.upper())
                params[key] = v

        control_in = os.path.join(output_dir, "control.in")
        env = Environment(
            loader=FileSystemLoader(self._template_dir),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        tmpl = template if template else self._template_file
        content = env.get_template(tmpl).render(**params)

        species_dir = self._get_basis_species_dir(basis_set)
        for elem in sorted(set(element_list)):
            basis_name = self._get_basis_file_name(elem)
            basis_path = os.path.join(species_dir, basis_name)
            if not os.path.exists(basis_path):
                raise FileNotFoundError(
                    f"Basis file not found: {basis_path} "
                    f"(element={elem}, basis_set={basis_set})"
                )
            with open(basis_path) as f_basis:
                content += f_basis.read()

        with open(control_in, "w") as f:
            f.write(content)
