"""Discover local instructions and explicitly trusted Python resources."""

import importlib.util
import json
import os
import re
import shlex
import stat
from pathlib import Path
from uuid import uuid4


def config_dir():
    return Path(os.getenv("CORPS_CONFIG_DIR", str(Path.home() / ".config" / "corps"))).expanduser()


def load_text(path, limit=65536):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Resource is larger than {limit} bytes: {path.name}")
    return data.decode("utf-8-sig")


def local_instruction(path, directory):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or path.resolve().parent != directory.resolve()):
            return None
        with path.open("rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                return None
            data = source.read(32769)
        if len(data) > 32768:
            raise ValueError(f"Instruction is larger than 32 KiB: {path.name}")
        return data.decode("utf-8-sig")
    except OSError:
        return None


class Resources:
    def __init__(self, directory=None, *, trust_project=False, extensions=(), load_extensions=True):
        cwd = Path(directory or Path.cwd()).resolve()
        self.root = cwd
        self.project = next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), cwd)
        self.home = config_dir()
        self.trust_project = trust_project
        self.extra_extensions = tuple(Path(path).expanduser().resolve() for path in extensions)
        self.load_extensions = load_extensions
        self.reload()

    def reload(self):
        if hasattr(self, "listeners"):
            self.notify("shutdown")
        self.settings = {}
        self.keybindings = {}
        self.templates = {}
        self.commands = {}
        self.tools = {}
        self.listeners = {}
        self.skills = {}
        packages = self.packages()
        layers = [self.home, *packages]
        if self.trust_project:
            layers.extend((self.project / ".pi", self.project / ".corps"))
        self.layers = layers
        for directory in layers:
            settings = directory / "settings.json"
            if settings.is_file():
                parsed = json.loads(load_text(settings))
                if not isinstance(parsed, dict):
                    raise ValueError("settings.json must contain an object")
                self.settings.update(parsed)
            keys = directory / "keybindings.json"
            if keys.is_file():
                configured = json.loads(load_text(keys))
                if not isinstance(configured, dict):
                    raise ValueError("keybindings.json must contain an object")
                self.keybindings.update(configured)
            for path in sorted((directory / "prompts").glob("*.md")):
                metadata, body = frontmatter(load_text(path))
                description = metadata.get("description") or (body.splitlines()[0] if body else "")
                self.templates[path.stem] = (str(description), body)
            for path in sorted((directory / "skills").glob("*/SKILL.md")) + sorted((directory / "skills").glob("*.md")):
                metadata, body = frontmatter(load_text(path))
                name = str(metadata.get("name") or (path.parent.name if path.name == "SKILL.md" else path.stem))
                self.skills[name] = (str(metadata.get("description", "")), path, body)

        instructions = []
        names = ("AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD")
        ancestry = [path for path in reversed(self.root.parents) if path.parent != path][-15:]
        for directory in [self.home, *ancestry, self.root]:
            for name in names:
                text = local_instruction(directory / name, directory)
                if text is not None:
                    instructions.append(f"## {name} ({directory.name})\n{text}")
                    break
        for filename in ("SYSTEM.md", "APPEND_SYSTEM.md"):
            path = next((directory / filename for directory in reversed(layers) if (directory / filename).is_file()), None)
            if path:
                instructions.append(load_text(path, 32768))
        self.instructions = "\n\n".join(instructions)

        if self.load_extensions:
            files = [path for layer in layers if layer.name != ".pi" for path in sorted((layer / "extensions").glob("*.py"))]
            for path in dict.fromkeys([*files, *self.extra_extensions]):
                self._load_extension(path)

    def packages(self):
        registry = self.home / "packages.json"
        if registry.is_file():
            return [Path(path).resolve() for path in json.loads(load_text(registry))]
        return []

    def theme(self, name):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("Choose a local theme name")
        origin = next((layer / "themes" / f"{name}.json" for layer in reversed(self.layers)
                       if (layer / "themes" / f"{name}.json").is_file()), None)
        if origin is None:
            raise ValueError("Theme not found")
        source = json.loads(load_text(origin))
        theme = {"accent": "cyan", "assistant": "blue"}
        for key in theme:
            value = source.get(key)
            if value is not None:
                if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}|[a-z]+(?:_[a-z]+)*", value):
                    raise ValueError(f"Invalid theme color: {key}")
                theme[key] = value
        return theme

    def keys(self, feature, *default):
        value = self.keybindings.get(feature)
        if value is None:
            return default
        if not isinstance(value, str) or not value:
            raise ValueError(f"Keybinding must be a string: {feature}")
        parts = value.lower().split("+")
        modifiers = {"ctrl": "c-", "shift": "s-"}
        if len(parts) == 1:
            return (parts[0],)
        if len(parts) == 2 and parts[0] == "alt":
            return "escape", parts[1]
        if len(parts) == 2 and parts[0] in modifiers:
            return (modifiers[parts[0]] + parts[1],)
        raise ValueError(f"Unsupported key combination: {feature}")

    def set_package(self, directory, *, remove=False):
        path = Path(directory).expanduser().resolve()
        paths = self.packages()
        if remove:
            paths = [item for item in paths if item != path]
        else:
            if not path.is_dir():
                raise ValueError("Choose an installed local package directory")
            if path not in paths:
                paths.append(path)
        self.home.mkdir(parents=True, exist_ok=True)
        temp = self.home / (".packages-" + uuid4().hex)
        try:
            with temp.open("x", encoding="utf-8") as stream:
                json.dump([str(item) for item in paths], stream, indent=2)
            os.replace(temp, self.home / "packages.json")
        finally:
            temp.unlink(missing_ok=True)

    def _load_extension(self, path):
        if path.suffix.lower() != ".py" or not path.is_file():
            raise ValueError("Extensions must be local Python files")
        spec = importlib.util.spec_from_file_location("corps_extension_" + uuid4().hex, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.setup(self)

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def notify(self, event, **data):
        for handler in self.listeners.get(event, ()):
            handler(data.copy())

    def register_command(self, name, description, handler):
        if name in self.commands or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("Extension command name is invalid or already registered")
        self.commands[name] = (description, handler)

    def register_tool(self, name, description, handler):
        if name in self.tools or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("Extension tool name is invalid or already registered")
        self.tools[name] = (description, handler)

    def expand(self, name, arguments):
        _, body = self.templates[name]
        args = shlex.split(arguments, posix=os.name != "nt")
        if os.name == "nt":
            args = [arg[1:-1] if arg[:1] == arg[-1:] and arg[:1] in {'"', "'"} else arg for arg in args]

        def substitute(match):
            offset, count, key, default, bare = match.groups()
            key = key or bare
            if offset is not None:
                start = int(offset) - 1
                return " ".join(args[start:start + int(count)] if count else args[start:]) if start >= 0 else ""
            if key in {"@", "ARGUMENTS"}:
                value = " ".join(args)
            else:
                index = int(key) - 1
                value = args[index] if 0 <= index < len(args) else ""
            return value or default or ""

        pattern = re.compile(r"\$\{@:(\d+)(?::(\d+))?\}|\$\{(@|\d+):-([^}]*)\}|\$(ARGUMENTS|@|\d+)")
        return pattern.sub(substitute, body)


def frontmatter(text):
    first, separator, rest = text.partition("\n")
    if first.strip() == "---" and separator:
        raw, separator, body = rest.partition("\n---\n")
        if separator:
            data = {}
            for line in raw.splitlines():
                key, delimiter, value = line.partition(":")
                if delimiter and key in {"description", "argument-hint", "name"}:
                    value = value.strip()
                    if value and value[:1] == value[-1:] and value[0] in {'"', "'"}:
                        value = value[1:-1]
                    data[key] = value
            return data, body.strip()
    return {}, text.strip()
