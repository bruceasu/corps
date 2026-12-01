"""Named terminal palettes shared by resource discovery and the interactive UI."""

import json
import re
from functools import lru_cache
from pathlib import Path

from _runtime.theme_colors import perceptual_hex


BUILTINS = Path(__file__).parent / "builtin" / "themes"
OPTIONAL_COLORS = {"scrollbarTrack": "muted", "scrollbarThumb": "text", "thinkingMax": "thinkingXhigh",
                   "searchMatchBg": "selectedBg", "searchMatchText": "text"}


class Theme(dict):
    def __init__(self, name, colors, source_path=None, appearance=None):
        super().__init__(colors)
        self.name = name
        self.source_path = source_path
        self.appearance = appearance

    def copy(self):
        return Theme(self.name, self, self.source_path, self.appearance)

    def replace(self, other):
        # Existing widget factories can retain the active palette between renders.
        self.clear()
        self.update(other)
        self.name, self.source_path, self.appearance = other.name, other.source_path, other.appearance


def _rich_color(value):
    if not isinstance(value, str):
        raise ValueError(f"Invalid theme color: {value!r}")
    try:
        from rich.color import Color, ColorParseError
    except ImportError:
        if re.fullmatch(r"#[0-9a-fA-F]{6}|[a-z]+(?:_[a-z]+)*|color\((?:[01]?\d\d?|2[0-4]\d|25[0-5])\)", value):
            return value
        raise ValueError(f"Invalid theme color: {value!r}")
    try:
        Color.parse(value)
    except ColorParseError as error:
        raise ValueError(f"Invalid theme color: {value!r}") from error
    return value


def _resolve_color(value, variables):
    visited = set()
    while isinstance(value, str):
        if value == "":
            return "default"
        if value.startswith("#"):
            if re.fullmatch(r"#[0-9a-fA-F]{3}", value):
                return "#" + "".join(ch * 2 for ch in value[1:].lower())
            if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                return value.lower()
            raise ValueError(f"Invalid theme color: {value}")
        if value.lower().startswith(("oklch(", "okhsl(")):
            try:
                return perceptual_hex(value)
            except ArithmeticError as error:
                raise ValueError(f"Invalid theme color: {value}") from error
        if value in visited:
            raise ValueError(f"Circular theme variable: {value}")
        if value not in variables:
            raise ValueError(f"Unknown theme variable: {value}")
        visited.add(value)
        value = variables[value]
    if type(value) is int and 0 <= value <= 255:
        return f"color({value})"
    raise ValueError(f"Invalid theme color: {value!r}")


@lru_cache(maxsize=1)
def _system_source():
    return json.loads((BUILTINS / "system.json").read_text(encoding="utf-8"))


def parse_theme(source, origin=None):
    label = origin.name if origin else "theme"
    if not isinstance(source, dict):
        raise ValueError(f"Expected an object in {label}")
    if isinstance(source, Theme):
        return Theme(source.name, {key: _rich_color(value) for key, value in source.items()},
                     source.source_path, source.appearance)
    name = source.get("name", origin.stem if origin else "<in-memory>")
    if not isinstance(name, str) or not name.strip() or any(ch in name for ch in "/\\\0"):
        raise ValueError(f"Invalid theme name in {label}")
    if "colors" not in source:
        return Theme(name, {"accent": _rich_color(source.get("accent", "cyan")),
                            "assistant": _rich_color(source.get("assistant", "blue"))}, origin)
    colors, variables = source["colors"], source.get("vars", {})
    if not isinstance(colors, dict) or not isinstance(variables, dict):
        raise ValueError(f"Expected color and variable maps in {label}")
    colors = dict(colors)
    for key, fallback in OPTIONAL_COLORS.items():
        if key not in colors and fallback in colors:
            colors[key] = colors[fallback]
    missing = _system_source()["colors"].keys() - colors.keys()
    if missing:
        raise ValueError(f"Missing theme color in {label}: {min(missing)}")
    appearance = source.get("appearance")
    if appearance not in (None, "dark", "light"):
        raise ValueError(f"Invalid theme appearance in {label}")
    palette = {key: _resolve_color(value, variables) for key, value in colors.items()}
    palette["assistant"] = palette["border"]
    return Theme(name, palette, origin, appearance)


@lru_cache(maxsize=3)
def _builtin(name):
    if name == "system":
        return parse_theme(_system_source())
    path = BUILTINS / f"{name}.json"
    return parse_theme(json.loads(path.read_text(encoding="utf-8")), path)


def builtin_theme(name):
    if name not in ("system", "dark", "light"):
        raise ValueError(f"Theme not found: {name}")
    return _builtin(name).copy()


def memory_theme(source):
    result = parse_theme(source)
    if not result.get("accent") or not result.get("assistant"):
        raise ValueError("A terminal palette needs accent and assistant colors")
    return result
