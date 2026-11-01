"""Fixed native training adapters; no framework imports at Bridge startup."""
from importlib import import_module

FRAMEWORKS = ("verl", "slime")

def get_framework(name="verl"):
    if name not in FRAMEWORKS:
        raise ValueError("UNSUPPORTED_TRAINING_FRAMEWORK")
    return import_module(f"{__name__}.{name}.jobs")
