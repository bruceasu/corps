"""Discover local instructions and explicitly trusted Python resources."""

import importlib.util
from copy import copy
import json
import os
import re
import shlex
import stat
import tempfile
from pathlib import Path
from uuid import uuid4

from extension_ui import ExtensionUI, TerminalInputListeners
from _runtime.file_lock import file_lock
from resource_packages import PackageStore
from themes import builtin_theme, parse_theme


def config_dir():
    configured = os.getenv("CORPS_CONFIG_DIR")
    return Path(configured).expanduser() if configured is not None else Path.home() / ".config" / "corps"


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


def linked_worktree_parent(project):
    """Return the main checkout only for a worktree nested inside it."""
    try:
        marker = local_instruction(project / ".git", project)
        prefix = "gitdir: "
        if not marker or not marker.startswith(prefix):
            return None
        gitdir = (project / marker[len(prefix):].strip()).resolve(strict=True)
        common = gitdir.parent.parent
        if (common.name != ".git" or common.parent not in project.parents
                or gitdir.parent.name != "worktrees"):
            return None
        pointer = local_instruction(gitdir / "commondir", gitdir)
        if (not pointer or (gitdir / pointer.strip()).resolve(strict=True) != common
                or not (gitdir / "HEAD").is_file() or not (common / "HEAD").is_file()):
            return None
        return common.parent
    except (OSError, ValueError, RuntimeError):
        return None


def merge_settings(base, overrides):
    merged = base.copy()
    for key, value in overrides.items():
        previous = merged.get(key)
        if isinstance(previous, dict) and isinstance(value, dict):
            value = merge_settings(previous, value)
        merged[key] = value
    return merged


_TOOL_ALIASES = {"read": "read-file", "write": "write-file", "edit": "edit-file",
                 "bash": "run-command", "ls": "list-files", "grep": "rg"}


def _tool_name(name):
    return _TOOL_ALIASES.get(name, name)


def _tool_modifier(name):
    return isinstance(name, str) and name.startswith(("+", "-"))


def _default_tools(entries):
    if entries is None:
        return None
    if not isinstance(entries, list) or any(
            not isinstance(name, str) or not name.strip("+-").strip() for name in entries):
        raise ValueError("defaultTools must be an array of tool names")
    selected = {_tool_name(name) for name in entries if not _tool_modifier(name)}
    if entries and not selected:
        selected.update(_TOOL_ALIASES[name] for name in ("read", "bash", "edit", "write"))
    for entry in entries:
        if entry.startswith("+"):
            selected.add(_tool_name(entry[1:]))
        elif entry.startswith("-"):
            selected.discard(_tool_name(entry[1:]))
    return selected


class Resources:
    def __init__(self, directory=None, *, trust_project=False, extensions=(), load_extensions=True,
                 config_home=None, package_records=None, load_context_files=True):
        cwd = Path(directory or Path.cwd()).resolve()
        self.root = cwd
        self.project = next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), cwd)
        self.home = Path(config_home or config_dir()).resolve()
        self.trust_project = trust_project
        self.extra_extensions = tuple(Path(path).expanduser().resolve() for path in extensions)
        self.load_extensions = load_extensions
        self.load_context_files = load_context_files
        self.configure_tools()
        self._load(package_records)

    def reload(self):
        candidate = copy(self)
        candidate._load()
        self.notify("shutdown")
        self.__dict__ = candidate.__dict__

    def _context_instructions(self):
        names = ("AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD")
        ancestry = [path for path in reversed(self.root.parents) if path.parent != path][-15:]
        contexts = {}
        for directory in dict.fromkeys([self.home, *ancestry, self.root]):
            for name in names:
                text = local_instruction(directory / name, directory)
                if text is not None:
                    contexts[directory] = (name, text)
                    break
        parent = linked_worktree_parent(self.project)
        if (parent in contexts and parent != self.home and self.project in contexts
                and contexts[parent][0] == contexts[self.project][0]):
            del contexts[parent]
        return [f"## {name} ({directory.name})\n{text}" for directory, (name, text) in contexts.items()]

    def _load(self, package_records=None):
        self.settings = {}
        self.keybindings = {}
        self.templates = {}
        self.commands = {}
        self.tools = {}
        self.listeners = {}
        self.skills = {}
        self.command_sources = {}
        store = PackageStore(self.home)
        rows = store.records() if package_records is None else package_records
        packages = {store.location(r): r for r in rows if r["enabled"]}
        self.package_exports = {layer: {kind: [] for kind in ("tools", "commands", "prompts", "skills", "themes")}
                                for layer in packages}
        layers = [self.home, *packages]
        if self.trust_project:
            layers.extend((self.project / ".pi", self.project / ".corps"))
        self.layers = layers
        for directory in layers:
            exports = self.package_exports.get(directory)
            if directory in packages and "snapshot" in packages[directory] and not directory.is_dir():
                raise ValueError(f"Missing installed snapshot for {packages[directory]['name']}")
            if exports is not None:
                exports["themes"] = sorted(theme.name for theme in self._local_themes(directory))
            settings = directory / "settings.json"
            if settings.is_file():
                parsed = json.loads(load_text(settings))
                if not isinstance(parsed, dict):
                    raise ValueError("settings.json must contain an object")
                previous = self.settings.get("defaultTools")
                entries = parsed.get("defaultTools")
                if isinstance(previous, list) and entries and isinstance(entries, list) and all(map(_tool_modifier, entries)):
                    parsed["defaultTools"] = previous + entries
                self.settings = merge_settings(self.settings, parsed)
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
                if exports is not None:
                    exports["prompts"].append(path.stem)
                self.command_sources["prompt", path.stem] = self._source_info(path, directory, packages)
            for path in sorted((directory / "skills").glob("*/SKILL.md")) + sorted((directory / "skills").glob("*.md")):
                metadata, body = frontmatter(load_text(path))
                name = str(metadata.get("name") or (path.parent.name if path.name == "SKILL.md" else path.stem))
                self.skills[name] = (str(metadata.get("description", "")), path, body)
                if exports is not None:
                    exports["skills"].append(name)
                self.command_sources["skill", name] = self._source_info(path, directory, packages)

        self.default_tools = _default_tools(self.settings.get("defaultTools"))
        instructions = self._context_instructions() if self.load_context_files else []
        for filename in ("SYSTEM.md", "APPEND_SYSTEM.md"):
            path = next((directory / filename for directory in reversed(layers) if (directory / filename).is_file()), None)
            if path:
                instructions.append(load_text(path, 32768))
        self.instructions = "\n\n".join(instructions)

        self.ui = ExtensionUI(self.configured_theme)
        self.autocomplete_factories = []
        self.terminal_input_listeners = TerminalInputListeners()
        self.editor_factory = []
        if self.load_extensions:
            files = {path.resolve(): layer for layer in layers if layer.name != ".pi"
                     for path in sorted((layer / "extensions").glob("*.py"))}
            files.update(dict.fromkeys(self.extra_extensions))
            for path, layer in files.items():
                before = set(self.commands)
                before_tools = set(self.tools)
                self._load_extension(path)
                if layer in packages:
                    self.package_exports[layer]["commands"].extend(sorted(self.commands.keys() - before))
                    self.package_exports[layer]["tools"].extend(sorted(self.tools.keys() - before_tools))
                for name in self.commands.keys() - before:
                    self.command_sources["extension", name] = self._source_info(path, layer, packages)

    def _source_info(self, path, directory, packages):
        info = {"path": str(path.absolute()), "source": "auto", "scope": "user", "origin": "top-level"}
        if directory is None:
            info.update(source="cli", scope="temporary")
        elif directory in packages:
            info.update(source="local", origin="package", baseDir=str(directory))
            row = packages[directory]
            if "snapshot" in row:
                info.update(packageName=row["name"], packageVersion=row["version"], packageSource=row["source"])
        elif directory != self.home:
            info["scope"] = "project"
        return info

    def configure_tools(self, *, tools=None, exclude=None, no_tools=False, no_builtin=False):
        self.tool_allowlist = None if tools is None else {_tool_name(name.strip()) for name in tools.split(",") if name.strip()}
        self.excluded_tools = {_tool_name(name.strip()) for name in (exclude or "").split(",") if name.strip()}
        self.no_tools = no_tools and self.tool_allowlist is None
        self.no_builtin_tools = no_builtin and self.tool_allowlist is None

    def tool_enabled(self, name):
        from tools import builtin_tools_dir

        if self.no_tools or name in self.excluded_tools:
            return False
        # subagent starts its own dispatcher without the parent session's tool selection.
        if name == "subagent" and (self.tool_allowlist is not None or self.excluded_tools
                                   or self.no_builtin_tools or self.default_tools is not None):
            return False
        if self.tool_allowlist is not None:
            return name in self.tool_allowlist
        builtin = (builtin_tools_dir() / name).is_dir()
        return not builtin or (not self.no_builtin_tools and (self.default_tools is None or name in self.default_tools))

    def packages(self):
        store = PackageStore(self.home)
        return [store.location(row) for row in store.records() if row["enabled"]]

    def _local_themes(self, directory):
        for path in sorted((directory / "themes").glob("*.json")):
            try:
                theme = self.read_theme(path)
            except (ValueError, OSError):
                continue
            if theme.name != "system":
                yield theme

    def _theme_catalog(self):
        catalog = {name: builtin_theme(name) for name in ("system", "dark", "light")}
        for directory in self.layers:
            catalog.update((theme.name, theme) for theme in self._local_themes(directory))
        return catalog

    def all_themes(self):
        ordered = sorted(self._theme_catalog().values(), key=lambda t: (t.name != "system", t.name.casefold(), t.name))
        return [{"name": t.name, "path": str(t.source_path) if t.source_path else None} for t in ordered]

    def theme(self, name):
        palette = self._theme_catalog().get(name) if isinstance(name, str) else None
        if palette is None:
            raise ValueError(f"Theme not found: {name}")
        return palette

    def configured_theme(self):
        name = self.settings.get("theme")
        if name:
            try:
                return self.theme(name)
            except (ValueError, OSError):
                pass
        return builtin_theme("system")

    @staticmethod
    def read_theme(origin):
        return parse_theme(json.loads(load_text(origin)), origin)

    def set_retry_enabled(self, enabled):
        self._update_setting("retry", {"enabled": enabled}, merge=True)

    def save_theme(self, name):
        self._update_setting("theme", name)

    def _update_setting(self, key, value, *, merge=False):
        def updated(settings):
            if not merge:
                return value
            previous = settings.get(key, {})
            if not isinstance(previous, dict):
                raise ValueError(f"Invalid {key} settings")
            return {**previous, **value}

        path = self.home / "settings.json"
        self.home.mkdir(parents=True, exist_ok=True)
        with file_lock(self.home / ".settings.lock"):
            effective = updated(self.settings)
            data = json.loads(load_text(path)) if path.exists() else {}
            if not isinstance(data, dict):
                raise ValueError("settings.json must contain an object")
            data[key] = updated(data)
            handle, temporary = tempfile.mkstemp(dir=self.home)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as out:
                    json.dump(data, out, ensure_ascii=False, indent=2)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, path)
                self.settings[key] = effective
            finally:
                Path(temporary).unlink(missing_ok=True)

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
        PackageStore(self.home).link(directory, remove=remove)

    def _load_extension(self, path):
        if path.suffix.lower() != ".py" or not path.is_file():
            raise ValueError("Extensions must be local Python files")
        spec = importlib.util.spec_from_file_location("corps_extension_" + uuid4().hex, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.ui.collecting_terminal_setup(self.autocomplete_factories, self.terminal_input_listeners,
                                               self.editor_factory):
            module.setup(self)

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def notify(self, event_name, **data):
        for handler in self.listeners.get(event_name, ()):
            handler(data.copy())

    def before_tool(self, call_id, action):
        """Handlers may edit the input in place or return a blocking decision."""
        for handler in tuple(self.listeners.get("tool_call", ())):
            decision = handler({"type": "tool_call", "toolCallId": call_id,
                                "toolName": action["name"], "input": action["args"]})
            if decision is None:
                continue
            if not isinstance(decision, dict) or type(decision.get("block")) is not bool:
                raise ValueError("Expected a tool_call decision with a boolean block")
            if decision["block"]:
                return str(decision.get("reason") or "Tool call blocked by extension")
        return None

    def after_tool(self, call_id, action, result):
        """Compose text replacements before any observer or model sees the receipt."""
        for handler in tuple(self.listeners.get("tool_result", ())):
            field = "output" if result["ok"] else "error"
            content = [{"type": "text", "text": str(result.get(field, ""))}]
            update = handler({"type": "tool_result", "toolCallId": call_id, "toolName": action["name"],
                              "input": action["args"], "isError": not result["ok"], "content": content})
            if update is None or update == {}:
                continue
            if not isinstance(update, dict) or set(update) - {"content", "isError"}:
                raise ValueError("Expected content or isError from tool_result")
            blocks = update.get("content", content)
            error = update.get("isError", not result["ok"])
            if (type(error) is not bool or not isinstance(blocks, list)
                    or not all(isinstance(b, dict) and b.get("type") == "text"
                               and isinstance(b.get("text"), str) for b in blocks)):
                raise ValueError("Expected text blocks and a boolean isError")
            # Replaced text must not leak the original through another envelope field.
            policy = (result.get("data") or {}).get("policy") if isinstance(result.get("data"), dict) else None
            result = {"ok": not error, "error" if error else "output": "\n".join(b["text"] for b in blocks)}
            if policy:
                result["data"] = {"policy": policy}
        return result

    def slash_prompt(self, command, arguments):
        if command in self.templates:
            return self.expand(command, arguments)
        if command.startswith("skill:") and command[6:] in self.skills:
            _, path, body = self.skills[command[6:]]
            return f"Use this skill for the request.\n\nSkill file: {path}\n{body}\n\nRequest: {arguments}"
        return None

    def list_commands(self):
        names = {}
        for source, entries in (("skill", self.skills), ("prompt", self.templates), ("extension", self.commands)):
            for name, (description, *_) in entries.items():
                key = "skill:" + name if source == "skill" else name
                names[key] = {"name": key, "description": description, "source": source}
                origin = self.command_sources.get((source, name))
                if origin:
                    names[key]["sourceInfo"] = origin.copy()
        return list(names.values())

    def register_command(self, name, description, handler):
        if not callable(handler):
            raise ValueError(f"Command handler must be callable: {name}")
        if name in self.commands or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("Extension command name is invalid or already registered")
        self.commands[name] = (description, handler)

    def register_tool(self, name, description, handler):
        if not callable(handler):
            raise ValueError(f"Tool handler must be callable: {name}")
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
