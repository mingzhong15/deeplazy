import json
import shutil
from datetime import datetime
from pathlib import Path

import h5py
import numpy as np
from dpdispatcher import Task

from . import register_step
from .base import Step
from .. import config
from .. import utils
from ..utils import resolve_backward_files


INFER_BACKWARD_FILES = [
    "inference/outputs/*/dft/**",
    "inference/outputs/*/deepx.log",
]


# ── TOML helpers ──────────────────────────────────────────────────────────────

def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        items = ", ".join(_toml_value(x) for x in v)
        return f"[{items}]"
    return str(v)


def _dict_to_toml(d, prefix=""):
    lines = []
    has_leaf = any(not isinstance(v, dict) for v in d.values())
    if prefix and has_leaf:
        lines.append(f"[{prefix}]")
    for key, value in d.items():
        if isinstance(value, dict):
            sub = f"{prefix}.{key}" if prefix else key
            lines.append(_dict_to_toml(value, sub))
        else:
            lines.append(f"{key} = {_toml_value(value)}")
    return "\n".join(lines)


def generate_infer_toml(*, inputs_dir, outputs_dir, model_dir,
                        workflow_name="workflow", deeph=None):
    deeph = deeph or {}
    cfg = {
        "system": {
            "note": f"dlazy: {workflow_name}",
            "device": deeph.get("device", "cpu"),
            "float_type": deeph.get("float_type", "fp32"),
            "random_seed": deeph.get("random_seed", 137),
            "log_level": deeph.get("log_level", "info"),
            "jax_memory_preallocate": False,
        },
        "data": {
            "inputs_dir": inputs_dir,
            "outputs_dir": outputs_dir,
            "dft": {"data_dir_depth": 0},
            "graph": {
                "dataset_name": workflow_name.upper(),
                "graph_type": "HS",
                "storage_type": deeph.get("storage_type", "disk"),
                "disk_shards_num": deeph.get("disk_shards_num", 1),
                "disk_shards_indices": [],
                "disk_mem_buffer_size": deeph.get("disk_mem_buffer_size", 2048),
                "parallel_num": deeph.get("graph_parallel_num", -1),
                "only_save_graph": False,
            },
        },
        "model": {
            "model_dir": model_dir,
            "load_model_type": "best",
            "load_model_epoch": -1,
        },
        "process": {
            "infer": {
                "output_type": "h5",
                "output_into": "to_output",
                "target_symmetrize": True,
                "multi_way_jit_num": deeph.get("jit_num", 4),
                "dataloader": {"batch_size": deeph.get("batch_size", 1)},
            },
        },
    }
    return _dict_to_toml(cfg)


# ── Step ──────────────────────────────────────────────────────────────────────

@register_step("deeph")
class DeepHStep(Step):
    type = "deeph"
    software_section = "infer"
    stdout_file = "infer.out"
    runner_mode = "single"

    def _resolve(self, key):
        val = self.defn.get(key)
        if not val:
            return None
        return str((Path(self.param["_base"]) / val).resolve())

    def _get_infer_toml(self, work_dir, local_inputs, outputs_dir, model_dir):
        deeph = self.mcfg.get("infer", {})
        src = deeph.get("infer_toml")

        if src:
            src_path = Path(src)
            if src_path.exists():
                text = src_path.read_text()
                text = text.replace("{inputs_dir}", str(local_inputs.resolve()))
                text = text.replace("{outputs_dir}", str(outputs_dir))
                text = text.replace("{model_dir}", model_dir)
                return text

        return generate_infer_toml(
            inputs_dir=str(local_inputs.resolve()),
            outputs_dir=str(outputs_dir),
            model_dir=model_dir,
            workflow_name=self.param.get("name", "workflow"),
            deeph=deeph,
        )

    def prepare(self):
        work_dir = Path(self.param["work_dir"])
        deeph = self.mcfg.get("infer", {})
        executable = deeph.get("executable", "deepx")

        if "/" in executable and not Path(executable).is_file():
            raise FileNotFoundError(
                f"infer: executable not found: {executable}"
            )

        infer_dir = work_dir / "inference"
        # Per-step outputs root: parallel hbench runs (different models) share
        # work_dir; a single shared outputs/ root lets find_latest_deeph_dir
        # hand model A inference to model B diag steps (observed cross-poison).
        outputs_dir = infer_dir / f"outputs_{self.name}"
        outputs_dir.mkdir(parents=True, exist_ok=True)

        force = self.defn.get("force", False)
        latest = config.find_latest_deeph_dir([str(outputs_dir)])

        if force:
            print("  force: re-running inference (force=True)")
            latest = None
        elif latest:
            current_model = self._resolve("model")
            meta_path = outputs_dir / ".metadata.json"
            model_changed = False
            if meta_path.exists():
                meta = json.loads(meta_path.read_text())
                if meta.get("model_path") != current_model:
                    print(f"  model changed: {meta.get('model_path')} -> {current_model}")
                    model_changed = True
                elif current_model and Path(current_model).is_dir():
                    current_mtime = Path(current_model).stat().st_mtime_ns
                    if meta.get("model_mtime") != current_mtime:
                        print(f"  model modified (mtime changed)")
                        model_changed = True
            if model_changed:
                print("  re-running inference due to model change")
                latest = None
            else:
                structures = utils.read_structures(self.param["structures"])
                needed = {sid for sid, _ in structures}
                existing = {p.parent.name for p in Path(latest).glob("*/hamiltonian_pred.h5")}
                missing = needed - existing

                if missing:
                    print(f"  partial: {len(existing)}/{len(needed)} structures done, "
                          f"{len(missing)} missing, re-running inference")
                    latest = None
                else:
                    print(f"  skip (done): inference already available at {latest}")
                    return []

        local_inputs = infer_dir / "inputs"
        # 重新推理时清理旧的 graph cache，避免 deepx 复用过期数据
        graph_dir = local_inputs / "graph"
        if graph_dir.exists():
            shutil.rmtree(graph_dir, ignore_errors=True)
        local_dft = local_inputs / "dft"
        structures = utils.read_structures(self.param["structures"])

        local_inputs.mkdir(parents=True, exist_ok=True)
        local_dft.mkdir(parents=True, exist_ok=True)

        # Idempotent build: only materialize per-sid dirs that lack any of
        # the required files. Existing complete dirs are reused as-is.
        required_files = ("POSCAR", "overlap.h5", "info.json", "hamiltonian.h5")
        inp = self._resolve("inputs_dir")

        built = 0
        n_reused = 0
        for sid, poscar in structures:
            struct_dir = local_dft / sid

            if all((struct_dir / n).exists() for n in required_files):
                n_reused += 1
                continue

            olp_dir = work_dir / "restart" / "olp" / sid
            has_olp = (olp_dir / "overlap.h5").exists()
            if not has_olp and inp:
                has_olp = (Path(inp) / sid / "overlap.h5").exists()
            if not has_olp:
                print(f"  WARNING: no OLP output for {sid}, skipping inference input")
                continue

            struct_dir.mkdir(parents=True, exist_ok=True)

            poscar_link = struct_dir / "POSCAR"
            if not poscar_link.exists():
                poscar_link.symlink_to(Path(poscar).resolve())

            for name in ("overlap.h5", "info.json"):
                target = struct_dir / name
                if target.exists():
                    continue
                src = olp_dir / name
                if not src.exists() and inp:
                    alt = Path(inp) / sid / name
                    if alt.exists():
                        src = alt
                if src.exists():
                    target.symlink_to(src)

            ham_path = struct_dir / "hamiltonian.h5"
            if not ham_path.exists() and (struct_dir / "overlap.h5").exists():
                try:
                    with h5py.File(struct_dir / "overlap.h5", "r") as src:
                        with h5py.File(ham_path, "w") as dst:
                            for key in src:
                                data = src[key][()]
                                if key == "entries":
                                    data = np.zeros_like(data)
                                dst.create_dataset(key, data=data)
                except Exception:
                    pass

            built += 1

        print(f"  build inputs: {local_dft} ({built} built, {n_reused} reused)")

        model_dir = self._resolve("model")
        if model_dir is None:
            print("  WARNING: step.defn.model not set in param.json")
            return []

        toml_text = self._get_infer_toml(work_dir, local_inputs, outputs_dir, model_dir)
        # Per-step toml: parallel hbench runs in one work_dir overwrite
        # each other mid-write otherwise (TOMLDecodeError).
        toml_name = f"_infer_{self.name}.toml"
        task_toml = work_dir / toml_name
        task_toml.write_text(toml_text)
        print(f"  gen: {toml_name} (model={model_dir})")

        forward = [toml_name]

        cmd = f"{executable} {toml_name}" if Path(executable).name.startswith("deeph") \
            else f"{executable} infer {toml_name}"

        env = deeph.get("env", {})
        if env:
            exports = " && ".join(f'export {k}="{v}"' for k, v in env.items())
            cmd = f"{exports} && {cmd}"

        tasks = [Task(
            command=cmd,
            task_work_path=".",
            forward_files=forward,
            backward_files=resolve_backward_files(self.mcfg, "infer", INFER_BACKWARD_FILES),
            outlog="infer.out",
        )]
        return tasks

    def collect(self):
        outputs_dir = Path(self.param["work_dir"]) / "inference" / f"outputs_{self.name}"
        latest = config.find_latest_deeph_dir([str(outputs_dir)])
        if latest:
            self.ctx["_deeph_dir"] = latest
            # Persist the binding step-name -> deeph_dir in record.dlazy so
            # downstream scf-restart steps can resolve THIS step's inference
            # across sessions (shared outputs dir holds multiple models).
            try:
                import json as _json
                record_path = Path(self.param["_base"]) / "record.dlazy"
                rec = {}
                if record_path.exists():
                    rec = _json.loads(record_path.read_text())
                entry = rec.get(self.name, {})
                if not isinstance(entry, dict):
                    entry = {}
                entry["deeph_dir"] = latest
                rec[self.name] = entry
                record_path.write_text(_json.dumps(rec, indent=2) + "\n")
            except Exception as e:
                print(f"  WARNING: could not persist deeph_dir to record: {e}")
            structures = utils.read_structures(self.param["structures"])
            done = len(list(Path(latest).iterdir())) if Path(latest).is_dir() else 0
            utils.print_progress_bar(done, len(structures), self.name)
            print(f"  deeph_dir: {latest} ({done} structures)")

            model_dir = self._resolve("model")
            if model_dir and Path(model_dir).is_dir():
                model_mtime = Path(model_dir).stat().st_mtime_ns
            else:
                model_mtime = None
            metadata = {
                "model_path": model_dir,
                "model_mtime": model_mtime,
                "timestamp": datetime.now().isoformat(),
            }
            (outputs_dir / ".metadata.json").write_text(json.dumps(metadata, indent=2))
