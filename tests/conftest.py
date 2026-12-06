import importlib.util
import sys
from pathlib import Path

# Import the engine package on its own, without Home Assistant installed.
ROOT = Path(__file__).resolve().parents[1]
_pkg = ROOT / "custom_components" / "loadprint" / "engine"
spec = importlib.util.spec_from_file_location("loadprint_engine", _pkg / "__init__.py", submodule_search_locations=[str(_pkg)])
mod = importlib.util.module_from_spec(spec)
sys.modules["loadprint_engine"] = mod
spec.loader.exec_module(mod)
