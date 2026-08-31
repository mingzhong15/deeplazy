from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dpdispatcher import Task

from .. import config as dlazy_config
from .. import utils
from ..utils import resolve_backward_files
from . import register_step
from .base import Step

SCF_BACKWARD_FILES = [
    "openmx.std",
    "hamiltonians_step*.h5",
    "density_matrixs_step*.h5",
    "density_step*.h5",
    "eigenvalues_step*.h5",
    "forces_step*.h5",
    "total_energy_step*.h5",
]


@dataclass
class SidInput:
    """One structure's SCF input preparation context (multiprocessing-safe)."""
    sid: str
    poscar: str
    work_dir: Path
    gen: object               # OpenMXGenerator | None
    openmx_defaults: dict
    init_source: str          # "deeph" | "prev" | "none"
    deeph_dir: Optional[str]
    prev_results: Optional[dict]
    check_pred: bool


@register_step("scf")
class SCFStep(Step):
    type = "scf"
    software_section = "fp"
    exportable = True
    runner_mode = "serial"

    def _get_openmx(self, key, default=None):
        return self.defn.get(key, self.param.get("openmx", {}).get(key, default))

    def _get_deeph(self, key, default=None):
        return self.mcfg.get("deeph", {}).get(key, default)

    def type_alias(self):
        return "fp"

    def _resolve_deeph_dir(self):
        # 1) explicit binding: step defn "deeph_step": "<infer step name>"
        # 2) naming convention: diag-<X> binds to infer-<X> if that step exists
        # 3) same-session ctx (engine ran the infer step just before)
        # 4) legacy fallback: latest dir under shared inference/outputs — only
        #    safe with a single infer step; warn when param defines several.
        import json as _json

        record = {}
        record_path = Path(self.param["_base"]) / "record.dlazy"
        if record_path.exists():
            try:
                record = _json.loads(record_path.read_text())
            except Exception:
                record = {}

        def _from_record(infer_name):
            entry = record.get(infer_name)
            if isinstance(entry, dict) and entry.get("deeph_dir"):
                d = entry["deeph_dir"]
                if Path(d).is_dir():
                    return d
            return None

        bound = self.defn.get("deeph_step")
        if bound:
            d = _from_record(bound)
            if d:
                return d
            print(f"  WARNING: deeph_step={bound} has no recorded deeph_dir "
                  f"(record.dlazy); falling back")

        # convention: diag-<X> <- infer-<X>
        name = self.defn.get("name", self.name)
        if name.startswith("diag-"):
            infer_name = "infer-" + name[len("diag-"):]
            step_names = [s.get("name") for s in self.param.get("steps", [])]
            if infer_name in step_names:
                d = _from_record(infer_name)
                if d:
                    return d
                print(f"  WARNING: {infer_name} has no recorded deeph_dir; "
                      f"falling back (re-run the infer step first)")

        ctx_dir = self.ctx.get("_deeph_dir")
        if ctx_dir:
            return ctx_dir

        candidates = []

        for s in self.param.get("steps", []):
            if s.get("type") in ("deeph",) and s.get("deeph_dir"):
                d = str((Path(self.param["_base"]) / s["deeph_dir"]).resolve())
                candidates.append(d)

        outputs_base = Path(self.param["work_dir"]) / "inference" / "outputs"
        candidates.append(str(outputs_base))
        # per-step outputs root (parallel-safe; see infer.py outputs_<name>)
        sname = self.defn.get("name", self.name)
        if sname.startswith("diag-"):
            suffix = sname[len("diag-"):]
            per_step = (Path(self.param["work_dir"]) / "inference"
                        / ("outputs_infer-" + suffix))
            candidates.insert(0, str(per_step))
        n_infer = sum(1 for s in self.param.get("steps", [])
                      if s.get("type") in ("deeph",))
        if n_infer > 1:
            print(f"  WARNING: {n_infer} infer steps share "
                  f"{outputs_base}; latest-dir fallback may bind the WRONG "
                  f"model. Set \"deeph_step\" on this step to bind explicitly.")
        return dlazy_config.find_latest_deeph_dir(candidates)

    def _prev_step_name(self):
        step_list = self.param.get("steps", [])
        prev_name = None
        for s in step_list:
            if s.get("name") == self.name:
                break
            if s.get("type") in ("scf", "scf-restart"):
                prev_name = s.get("name")
        return prev_name

    def _build_prev_h_map(self, work_dir):
        prev_name = self._prev_step_name()
        if not prev_name:
            return {}
        ctx_key = f"_final_h_{prev_name}"
        if ctx_key in self.ctx:
            return self.ctx[ctx_key]
        prev_dir = Path(work_dir) / "restart" / prev_name
        if not prev_dir.is_dir():
            return {}
        by_sid = {}
        for f in prev_dir.glob("*/hamiltonians_step*.h5"):
            by_sid.setdefault(f.parent.name, []).append(f)
        return {sid: str(sorted(files, key=utils.natural_key)[-1]) for sid, files in by_sid.items()}

    def _prepare_one(self, inp: SidInput):
        """Worker fn for multiprocessing: generate openmx_in.dat for one sid.

        Returns (sid, status). status: 'gen' | 'gen_link' | 'skip' |
        'skip_link' | 'nogen' | 'err_deeph_dir' | 'err_deeph_file:<path>'.
        Side effect: writes openmx_in.dat and creates hamiltonian_pred.h5
        symlink to step_dir.
        """
        step_dir = Path(inp.work_dir) / "restart" / self.name / inp.sid
        step_dir.mkdir(parents=True, exist_ok=True)
        pred_link = step_dir / "hamiltonian_pred.h5"
        inp_path = step_dir / "openmx_in.dat"
        std_path = step_dir / "openmx.std"

        # In easy mode, skip already-finished sids.
        # In massive mode, never skip here - wf_runner handles skip per-sid
        # at execution time so the submission_hash stays stable.
        if not self._is_massive() and utils.check_finished(std_path):
            stale = False
            if inp.init_source == "deeph" and pred_link.is_symlink() and std_path.exists():
                stale = pred_link.lstat().st_mtime_ns > std_path.stat().st_mtime_ns
            if not stale:
                return inp.sid, "skip"

        if not inp_path.exists():
            if inp.gen:
                inp.gen.generate(str(inp.poscar), output_dir=str(step_dir),
                             max_iter=self._get_openmx("max_iter", 200),
                             mixing_type=self._get_openmx("mixing_type", "RMM-DIISH"),
                             scf_criterion=self._get_openmx("scf_criterion", 1e-6),
                             startpulay=self._get_openmx("startpulay",
                                                          inp.openmx_defaults.get("startpulay", 3)),
                             mixing_history=self._get_openmx("mixing_history",
                                                              inp.openmx_defaults.get("mixing_history", 30)),
                             init_mixing_weight=self._get_openmx("init_mixing_weight",
                                     inp.openmx_defaults.get("init_mixing_weight", 0.3)),
                             max_mixing_weight=self._get_openmx("max_mixing_weight",
                                    inp.openmx_defaults.get("max_mixing_weight", 0.8)),
                             detailed_output=self._get_openmx("detailed_output",
                                      inp.openmx_defaults.get("detailed_output", False)),
                             step1_mix_h=self._get_openmx("step1_mix_h",
                                inp.openmx_defaults.get("step1_mix_h", False)),
                             step_output=self._get_openmx("step_output"),
                             gauge_align_edm=self._get_openmx("gauge_align_edm", False),
                             h_pred_delta=self._get_openmx("h_pred_delta", False),
                             force_component=self._get_openmx("force_component", False),
                             hs_fileout=self._get_openmx("hs_fileout", True),
                             kgrid=self._get_openmx("kgrid", None))
                if inp_path.exists() and "scf.OverlapOnly" not in inp_path.read_text():
                    with open(inp_path, "a") as f:
                        f.write("\nscf.OverlapOnly     Off\n")
            else:
                return inp.sid, "nogen"

        # Link hamiltonian_pred.h5 from deeph or prev step
        if inp.init_source == "none":
            return inp.sid, "skip_link"
        elif inp.init_source == "deeph":
            if not inp.deeph_dir:
                if inp.check_pred:
                    return inp.sid, "err_deeph_dir"
                return inp.sid, "skip_link"
            src = (Path(inp.deeph_dir) / inp.sid / "hamiltonian_pred.h5").resolve()
            if not src.exists():
                if inp.check_pred:
                    return inp.sid, f"err_deeph_file:{src}"
                return inp.sid, "skip_link"
            if pred_link.is_symlink() or pred_link.exists():
                pred_link.unlink()
            pred_link.symlink_to(src)
            return inp.sid, "link"
        elif inp.init_source == "prev":
            src_path = None
            if inp.prev_results:
                src_path = inp.prev_results.get(inp.sid)
            if src_path and Path(src_path).exists():
                if pred_link.is_symlink() or pred_link.exists():
                    pred_link.unlink()
                pred_link.symlink_to(Path(src_path).resolve())
                return inp.sid, "link"
            return inp.sid, "skip_link"
        return inp.sid, "skip_link"

    def _prepare(self, check_pred):
        work_dir = Path(self.param["work_dir"])
        openmx_defaults = self.param.get("openmx", {})

        executable = self._get_software("executable", "openmx")
        mpi_cmd_tmpl = self._get_software("mpi_cmd", "mpirun -np {cpus}")
        cpus = self._get_software("cpus_per_task", 64)

        Gen = dlazy_config.resolve_openmx_generator()
        data_path = self._get_software("data_path")
        gen = (Gen(data_path=data_path,
                   niggli=self._get_openmx("poscar_niggli", True),
                   prim=self._get_openmx("poscar_prim", True))
               if Gen and data_path else None)

        structures = utils.read_structures(self.param["structures"])
        init_source = self.defn.get("init_from", "deeph")
        prev_results = self._build_prev_h_map(work_dir) if init_source == "prev" else {}
        deeph_dir = self._resolve_deeph_dir() if init_source == "deeph" else None

        # Honor _sid_filter if set (massive --retry-failed / --only-sids)
        sid_filter = self.ctx.get("_sid_filter")
        if sid_filter is not None:
            structures = [(sid, p) for sid, p in structures if sid in sid_filter]
            print(f"  [{self.name}] sid filter: {len(structures)} of {len(sid_filter)} requested")

        inputs = [SidInput(sid=sid, poscar=poscar, work_dir=work_dir, gen=gen,
                            openmx_defaults=openmx_defaults, init_source=init_source,
                            deeph_dir=deeph_dir, prev_results=prev_results,
                            check_pred=check_pred)
                  for sid, poscar in structures]

        # Generate inputs: parallel in massive mode, serial in easy mode.
        # multiprocessing is safe here because gen.generate is CPU-bound
        # jinja2 rendering and SidInput is a picklable dataclass.
        if self._is_massive() and gen and len(inputs) > 1:
            import multiprocessing
            nproc = min(8, multiprocessing.cpu_count(), len(inputs))
            with multiprocessing.Pool(nproc) as pool:
                results = pool.map(self._prepare_one, inputs)
        else:
            results = [self._prepare_one(i) for i in inputs]

        # Tally and print progress
        counts = {}
        for sid, status in results:
            counts[status] = counts.get(status, 0) + 1
        total = len(structures)
        utils.print_progress_bar(total, total, self.name)
        parts = [f"{v} {k}" for k, v in counts.items() if v]
        if parts:
            print(f"  [{self.name}] " + ", ".join(parts))

        # Surface errors regardless of mode
        for sid, status in results:
            if status.startswith("err_"):
                if "dir" in status:
                    print(f"  ERROR: no inference dir, cannot init {sid}/{self.name}")
                else:
                    print(f"  ERROR: {status.split(':', 1)[-1]} not found for {sid}/{self.name}")
            elif status == "nogen":
                print(f"  WARNING: no generator for {sid}/{self.name}")

        # Build dpdispatcher Tasks
        # easy mode: 1 Task per structure (legacy). Skip sids that were
        #   already finished (status == 'skip') so we don't resubmit them.
        # massive mode: 1 Task per K-sid manifest via build_manifest_tasks.
        #   Include all sids (even 'skip') so submission_hash is stable
        #   across re-runs; wf_runner skips ok sids at execution time.
        if self._is_massive():
            all_sids = [sid for sid, _ in structures]
            if not all_sids:
                return []
            return self.build_manifest_tasks(
                all_sids,
                exe=executable,
                mpi_cmd_tmpl=mpi_cmd_tmpl,
                cpus=cpus,
                forward_extra=[f"restart/{self.name}/*/openmx_in.dat",
                                f"restart/{self.name}/*/hamiltonian_pred.h5"],
                backward_files=[f"restart/{self.name}/*/openmx.std",
                                f"restart/{self.name}/*/hamiltonians_step*.h5"],
                outlog="openmx.out",
            )

        # easy mode: per-structure Task
        tasks = []
        for (sid, _), (_, status) in zip(structures, results):
            if status == "skip":
                continue
            step_dir = work_dir / "restart" / self.name / sid
            pred_link = step_dir / "hamiltonian_pred.h5"
            work_path = Path("restart") / self.name / sid
            forward = ["openmx_in.dat"]
            if pred_link.is_symlink() or pred_link.exists():
                forward.append("hamiltonian_pred.h5")
            tasks.append(Task(
                command=utils.make_mpi_cmd(mpi_cmd_tmpl, executable, cpus,
                                           input_file="openmx_in.dat"),
                task_work_path=str(work_path),
                forward_files=forward,
                backward_files=resolve_backward_files(self.mcfg, "fp", SCF_BACKWARD_FILES),
                outlog="openmx.out",
            ))
        return tasks

    def prepare(self):
        return self._prepare(check_pred=False)

    def collect(self):
        work_dir = Path(self.param["work_dir"])
        structures = utils.read_structures(self.param["structures"])
        known_sids = {sid for sid, _ in structures}
        step_dir = work_dir / "restart" / self.name
        by_sid = {}
        if step_dir.is_dir():
            for f in step_dir.glob("*/hamiltonians_step*.h5"):
                sid = f.parent.name
                if sid in known_sids:
                    by_sid.setdefault(sid, []).append(f)
        final_h = {sid: str(sorted(files, key=utils.natural_key)[-1]) for sid, files in by_sid.items()}
        self.ctx[f"_final_h_{self.name}"] = final_h
        utils.print_progress_bar(len(final_h), len(structures), self.name)


@register_step("scf-restart")
class SCFRestartStep(SCFStep):
    runner_mode = "serial"

    def prepare(self):
        return self._prepare(check_pred=True)
