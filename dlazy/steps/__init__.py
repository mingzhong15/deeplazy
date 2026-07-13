from .base import Step

_registry = {}


def register_step(type_name):
    def decorator(cls):
        cls.type = type_name
        _registry[type_name] = cls
        return cls
    return decorator


def create_step(defn, param, mcfg, ctx):
    type_name = defn.get("type")
    engine = param.get("fp_engine", "openmx")
    # Route generic step types to calculator-specific implementations
    # based on the global fp_engine setting. Users write {"type": "scf"}
    # and the factory dispatches to SCFStep or AimsSCFStep as appropriate.
    if engine != "openmx" and type_name in ("scf", "scf-restart", "olp"):
        routed = f"{engine}-{type_name}"
        if routed in _registry:
            type_name = routed
    if type_name not in _registry:
        raise ValueError(f"Unknown step type: {type_name}. Available: {list(_registry)}")
    return _registry[type_name](defn, param, mcfg, ctx)


from . import olp, scf, infer, aims_scf
