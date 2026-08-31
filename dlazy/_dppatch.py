"""Lightweight dpdispatcher.contexts loader.

dpdispatcher's ``contexts/__init__.py`` eagerly imports *all* context
modules (ssh/hdfs/dp_cloud_server/openapi/local/lazy_local) via a glob
loop at import time.  ``ssh_context`` pulls in ``paramiko`` and the
``dp_cloud_server``/``openapi`` contexts pull in ``tqdm``/``requests``/
``bohrium``, none of which are needed for the ``LocalContext`` /
``LazyLocalContext`` workflows that dlazy uses.

On NFS-backed HPC home dirs the cold import of paramiko can take tens
of seconds (observed >90s on tj.3k).  This module installs a
``sys.meta_path`` finder that intercepts the import of
``dpdispatcher.contexts`` and loads *only* the two local context
modules directly from file, skipping the expensive eager glob.

Set ``DLAZY_LIGHT_CONTEXTS=0`` to disable this shim and restore
upstream dpdispatcher behaviour (useful if you actually need an
SSH/remote context).
"""

import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys

# Only load these context submodules; the rest (ssh/hdfs/dp_cloud_server/
# openapi) carry heavy imports we want to avoid.
_LIGHT_CONTEXTS = ("local_context", "lazy_local_context")

_DEFAULT_ON = os.environ.get("DLAZY_LIGHT_CONTEXTS", "1") != "0"


class _LightContextLoader(importlib.abc.Loader):
    """Build a synthetic ``dpdispatcher.contexts`` package."""

    def __init__(self, pkg_dir, fullname):
        self._pkg_dir = pkg_dir
        self._fullname = fullname

    def create_module(self, spec):
        # Return None so importlib produces a plain module; we populate it
        # in exec_module. (Returning module_from_spec here recurses forever.)
        return None

    def exec_module(self, module):
        # Mark as a package so submodules can be imported under it.
        module.__path__ = [str(self._pkg_dir)]
        module.__package__ = self._fullname
        for name in _LIGHT_CONTEXTS:
            sub_file = self._pkg_dir / f"{name}.py"
            if not sub_file.exists():
                continue
            sub_fullname = f"{self._fullname}.{name}"
            sub_spec = importlib.util.spec_from_file_location(
                sub_fullname, sub_file, loader=importlib.machinery.SourceFileLoader(
                    sub_fullname, str(sub_file)),
            )
            sub_mod = importlib.util.module_from_spec(sub_spec)
            sys.modules[sub_fullname] = sub_mod
            sub_spec.loader.exec_module(sub_mod)
            setattr(module, name, sub_mod)


class _ContextsFinder(importlib.abc.MetaPathFinder):
    """Resolve ``dpdispatcher.contexts`` without executing its ``__init__``."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "dpdispatcher.contexts":
            return None
        parent = sys.modules.get("dpdispatcher")
        if parent is None or not getattr(parent, "__path__", None):
            return None
        pkg_dir = None
        for entry in parent.__path__:
            candidate = os.path.join(entry, "contexts")
            if os.path.isdir(candidate):
                pkg_dir = __import__("pathlib").Path(candidate)
                break
        if pkg_dir is None:
            return None
        loader = _LightContextLoader(pkg_dir, fullname)
        return importlib.machinery.ModuleSpec(
            fullname, loader, is_package=True, origin=str(pkg_dir / "__init__.py"),
        )


def install():
    """Install the finder at the head of ``sys.meta_path`` (idempotent)."""
    for f in sys.meta_path:
        if getattr(f, "_dlazy_light_contexts", False):
            return
    finder = _ContextsFinder()
    finder._dlazy_light_contexts = True
    sys.meta_path.insert(0, finder)


if _DEFAULT_ON:
    install()
