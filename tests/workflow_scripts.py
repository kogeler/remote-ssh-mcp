# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Load the workflow scripts under the names their siblings use."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"


def load_script(name: str, path: Path | None = None) -> ModuleType:
    """Load one script by exact path, reusing the module its siblings loaded."""
    location = SCRIPTS / f"{name}.py" if path is None else path
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "__file__", None) == str(location):
        return existing
    spec = importlib.util.spec_from_file_location(name, location)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
