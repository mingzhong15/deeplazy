__version__ = "0.1.0"

# Install the lightweight dpdispatcher.contexts loader *before* anything
# imports dpdispatcher, so the heavy paramiko/tqdm/requests contexts are
# skipped. See dlazy/_dppatch.py for details.
from . import _dppatch  # noqa: F401

__all__ = ["Workflow"]


def __getattr__(name):
    if name == "Workflow":
        from .engine import Workflow
        return Workflow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
