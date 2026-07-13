from pathlib import Path

from dpdispatcher import Task

from .. import config as dlazy_config
from .. import utils
from ..utils import resolve_backward_files
from . import register_step
from .base import Step


AIMS_BACKWARD_FILES = [
    "aims.log",
    "*.h5",
    "*.csc",
    "control.in",
    "geometry.in",
]


def _count_atoms(poscar_path):
    with open(poscar_path) as f:
        lines = f.readlines()
    return sum(int(x) for x in lines[6].strip().split())


@register_step("aims-scf")
class AimsSCFStep(Step):
    """FHI-aims SCF step. Generates control.in + geometry.in from POSCAR,
    submits via MPI, and collects results.

    Registered as the internal type "aims-scf". Users write {"type": "scf"}
    with "fp_engine": "aims" in param.json; the factory routes accordingly.
    """

    type = "aims-scf"
    stdout_file = "aims.log"
    input_files = ("control.in", "geometry.in")
    skip_on_cleanup = ("control.in", "geometry.in", "hamiltonian_pred.h5")
    exportable = False
    software_section = "aims"
    completion_marker = "Have a nice day."

    def _get_aims(self, key, default=None):
        return self.defn.get(key, self.param.get("aims", {}).get(key, default))

    def _prepare(self, check_pred):
        tasks = []
        work_dir = Path(self.param["work_dir"])

        executable = self._get_software("executable", "aims.x")
        species_defaults = self._get_software("species_defaults")
        mpi_cmd_tmpl = self._get_software("mpi_cmd", "mpirun -np {cpus}")
        cpus = self._get_software("cpus_per_task", 64)

        Gen = dlazy_config.resolve_aims_generator()
        gen = Gen(species_defaults_root=species_defaults) if Gen and species_defaults else None

        structures = utils.read_structures(self.param["structures"])

        basis_set = self._get_aims("basis_set", "tight_no_fg")
        functional = self._get_aims("functional", "PBE")
        dimensionality = self._get_aims("dimensionality", 3)

        total = len(structures)
        done = 0
        n_gen = 0
        n_skip = 0

        for sid, poscar in structures:
            done += 1
            step_dir = work_dir / "restart" / self.name / sid
            step_dir.mkdir(parents=True, exist_ok=True)

            log_path = step_dir / self.stdout_file
            if utils.check_finished(log_path, marker=self.completion_marker):
                n_skip += 1
                utils.update_progress(done, total, self.name)
                continue

            ctrl_path = step_dir / "control.in"
            geom_path = step_dir / "geometry.in"
            if not ctrl_path.exists() or not geom_path.exists():
                if gen:
                    n_atoms = _count_atoms(poscar)
                    sc_accuracy_etot = n_atoms * 1e-6

                    scf_params = {
                        "sc_accuracy_etot": sc_accuracy_etot,
                    }
                    for k in ("sc_iter_limit", "sc_accuracy_rho", "sc_accuracy_eev",
                              "occupation_type", "mixer", "charge_mix_param",
                              "n_max_pulay", "relativistic", "basis_threshold"):
                        v = self._get_aims(k)
                        if v is not None:
                            scf_params[k] = v

                    gen.generate(
                        str(poscar), output_dir=str(step_dir),
                        basis_set=basis_set,
                        functional=functional,
                        dimensionality=dimensionality,
                        restart_mode=None,
                        output=self._get_aims("output", "rs_matrices"),
                        scf_params=scf_params,
                    )
                    n_gen += 1
                else:
                    print(f"\n  WARNING: no generator for {sid}/{self.name}")

            work_path = Path("restart") / self.name / sid
            forward = ["control.in", "geometry.in"]
            tasks.append(Task(
                command=utils.make_mpi_cmd(mpi_cmd_tmpl, executable, cpus,
                                           input_file=None, stdout_file=self.stdout_file),
                task_work_path=str(work_path),
                forward_files=forward,
                backward_files=resolve_backward_files(self.mcfg, self.software_section,
                                                      AIMS_BACKWARD_FILES),
                outlog=self.stdout_file,
            ))

            utils.update_progress(done, total, self.name)

        print()
        if n_gen or n_skip:
            print(f"  [{self.name}] {n_gen} gen, {n_skip} skip")

        return tasks

    def prepare(self):
        return self._prepare(check_pred=False)

    def collect(self):
        work_dir = Path(self.param["work_dir"])
        structures = utils.read_structures(self.param["structures"])
        done = 0
        step_dir = work_dir / "restart" / self.name
        if step_dir.is_dir():
            for sid, _ in structures:
                log_path = step_dir / sid / self.stdout_file
                if utils.check_finished(log_path, marker=self.completion_marker):
                    done += 1
        utils.print_progress_bar(done, len(structures), self.name)


@register_step("aims-scf-restart")
class AimsSCFRestartStep(AimsSCFStep):
    """AIMS SCF step that requires an existing DeepH prediction.

    Currently behaves like AimsSCFStep (cold start). When DeepH warmstart
    support is added, this step will error if no prediction is found,
    mirroring the OpenMX SCFRestartStep pattern.
    """

    type = "aims-scf-restart"

    def prepare(self):
        return self._prepare(check_pred=True)
