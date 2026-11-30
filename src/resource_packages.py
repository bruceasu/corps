"""Local live links and versioned snapshots for Python resource packages."""

import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from uuid import uuid4

from _runtime.file_lock import file_lock


MANIFEST = "corps-package.json"
DIRECTORIES = ("extensions", "skills", "prompts", "themes")
ROOT_FILES = (MANIFEST, "settings.json", "keybindings.json", "SYSTEM.md", "APPEND_SYSTEM.md")


def read_manifest(root):
    with (root / MANIFEST).open(encoding="utf-8-sig") as stream:
        manifest = json.load(stream)
    if not isinstance(manifest, dict):
        raise ValueError(f"{MANIFEST} must contain an object")
    name, version = manifest.get("name"), manifest.get("version")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,95}", name):
        raise ValueError(f"Invalid package name in {MANIFEST}")
    if not isinstance(version, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,95}", version):
        raise ValueError(f"Invalid or missing package version in {MANIFEST}")
    return name, version


def copy_package(source, target):
    def copy_entry(path, destination):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked entries cannot be installed: {path.relative_to(source)}")
        if stat.S_ISDIR(info.st_mode):
            destination.mkdir()
            for item in path.iterdir():
                if not item.name.startswith(".") and item.name != "__pycache__" and item.suffix != ".pyc":
                    copy_entry(item, destination / item.name)
        elif stat.S_ISREG(info.st_mode):
            shutil.copyfile(path, destination)
        else:
            raise ValueError(f"Unsupported resource file: {path.relative_to(source)}")

    if not (source / MANIFEST).is_file():
        raise ValueError(f"Expected {MANIFEST} in {source}")
    for name in (*ROOT_FILES, *DIRECTORIES):
        path = source / name
        if os.path.lexists(path):
            if (name in DIRECTORIES and not path.is_dir()) or (name in ROOT_FILES and not path.is_file()):
                raise ValueError(f"Unexpected file type for {name}")
            if target.is_relative_to(path):
                raise ValueError("Package source would include its installation directory")
            copy_entry(path, target / name)


class PackageStore:
    def __init__(self, home):
        self.home = Path(home).resolve()
        self.registry = self.home / "packages.json"
        self.cache = self.home / "package-store"

    def records(self):
        try:
            with self.registry.open(encoding="utf-8-sig") as stream:
                raw = json.load(stream)
        except FileNotFoundError:
            return []
        if not isinstance(raw, list):
            raise ValueError("packages.json must contain a list")
        rows = []
        for item in raw:
            if isinstance(item, str):
                item = {"source": str(Path(item).resolve()), "enabled": True}
            if (not isinstance(item, dict) or not isinstance(item.get("source"), str)
                    or not Path(item["source"]).is_absolute() or type(item.get("enabled")) is not bool):
                raise ValueError("Invalid package record in packages.json")
            if "snapshot" in item and (not isinstance(item["snapshot"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", item["snapshot"])
                    or not all(isinstance(item.get(k), str) for k in ("name", "version"))):
                raise ValueError("Invalid installed snapshot in packages.json")
            rows.append(item)
        return rows

    def location(self, row):
        return self.cache / row["snapshot"] if "snapshot" in row else Path(row["source"])

    def _publish(self, before, after):
        self.home.mkdir(parents=True, exist_ok=True)
        with file_lock(self.home / ".packages.lock"):
            if self.records() != before:
                raise ValueError("Package settings changed during this operation. Retry with the current list.")
            # Keep existing live links readable in their original list-of-paths format.
            data = [r["source"] if "snapshot" not in r and r["enabled"] else r for r in after]
            fd, name = tempfile.mkstemp(dir=self.home)
            temp = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.registry)
            finally:
                temp.unlink(missing_ok=True)

    @staticmethod
    def find(rows, selector, *, missing_ok=False):
        path = Path(selector).expanduser().resolve()
        matches = [item for item in rows if item.get("name") == str(selector) or Path(item["source"]) == path]
        if not matches and missing_ok:
            return None
        if len(matches) != 1:
            raise ValueError(f"Expected one registered package matching {selector}")
        return matches[0]

    def link(self, directory, *, remove=False):
        source = Path(directory).expanduser().resolve()
        rows = self.records()
        matches = [item for item in rows if Path(item["source"]) == source]
        if remove:
            if matches:
                self._publish(rows, [r for r in rows if r not in matches])
        elif not source.is_dir():
            raise ValueError("Choose an existing local package directory")
        elif not matches:
            self._publish(rows, [*rows, {"source": str(source), "enabled": True}])

    def _validate(self, rows, candidate):
        from resources import Resources

        active = [{**r, "enabled": True} if r is candidate else r for r in rows]
        preview = Resources(self.home, config_home=self.home, package_records=active)
        try:
            root = self.location(candidate)
            if not root.is_dir():
                raise ValueError(f"Package directory is missing: {root}")
            for theme in sorted((root / "themes").glob("*.json")):
                preview.read_theme(theme)
            if preview.settings.get("theme"):
                preview.theme(preview.settings["theme"])
            if preview.keybindings:
                from prompt_toolkit.key_binding import KeyBindings
                keys = KeyBindings()
                for feature in preview.keybindings:
                    keys.add(*preview.keys(feature))
            return preview.package_exports[root]
        finally:
            preview.notify("shutdown")

    def install(self, source=None, *, update=None):
        rows = self.records()
        old = self.find(rows, update) if update is not None else None
        if old is not None and "snapshot" not in old:
            raise ValueError("Live links read the source directly. Use install to convert a link to a snapshot.")
        if source is None and old is None:
            raise ValueError("Provide a local package directory")
        directory = Path(source if source is not None else old["source"]).expanduser().resolve()
        self.cache.mkdir(parents=True, exist_ok=True)
        snapshot = self.cache / uuid4().hex
        snapshot.mkdir()
        published = False
        try:
            copy_package(directory, snapshot)
            name, version = read_manifest(snapshot)
            if old and old["name"] != name:
                raise ValueError(f"Update must keep the package name {old['name']}")
            if old is None:
                old = next((r for r in rows if "snapshot" not in r and Path(r["source"]) == directory), None)
            if any(r is not old and (r.get("name") == name or Path(r["source"]) == directory) for r in rows):
                raise ValueError("Package is already registered. Choose update for an installed package.")
            candidate = {"name": name, "version": version, "source": str(directory), "snapshot": snapshot.name,
                         "enabled": old["enabled"] if old else True}
            after = [candidate if r is old else r for r in rows] if old else [*rows, candidate]
            candidate["exports"] = self._validate(after, candidate)
            self._publish(rows, after)
            published = True
            return candidate
        finally:
            if not published and not any(row.get("snapshot") == snapshot.name for row in self.records()):
                # Only this newly allocated, unpublished directory is ours to discard.
                shutil.rmtree(snapshot)

    def change(self, action, selector):
        rows = self.records()
        old = self.find(rows, selector, missing_ok=action == "remove")
        if old is None:
            return
        if action == "remove":
            self._publish(rows, [r for r in rows if r is not old])
            return
        if action not in ("enable", "disable"):
            raise ValueError("Expected enable, disable or remove")
        enabled = action == "enable"
        if old["enabled"] == enabled:
            return
        updated = {**old, "enabled": enabled}
        after = [updated if r is old else r for r in rows]
        if enabled:
            exports = self._validate(after, updated)
            if "snapshot" in updated:
                updated["exports"] = exports
        self._publish(rows, after)
