"""Locate a secretary application package without importing application code."""

import os
from pathlib import Path
import re


def application_tools_dir():
    configured = os.getenv("CORPS_APPLICATION_TOOLS_DIR")
    legacy = os.getenv("CORPS_APPLICATIONS_DIR")
    if configured:
        directory = Path(configured).expanduser().resolve()
    elif legacy:
        directory = Path(legacy).expanduser().resolve() / "tools"
    else:
        secretary = Path(__file__).resolve().parents[2].parent / "personal-secretary"
        directory = secretary / "tools"
        if not directory.is_dir():
            directory = secretary / "applications" / "tools"
    return directory if directory.is_dir() else None


def application_tool_home(name):
    directory = application_tools_dir()
    if directory is None or not re.fullmatch(r"[\w-][\w.-]*", name):
        return None
    entry = directory / name
    if (entry.is_dir() and entry.resolve().parent == directory.resolve()
            and any((entry / filename).is_file() for filename in ("tool.yaml", "tool.yml", "tool.json"))):
        return entry.resolve()
    return None
