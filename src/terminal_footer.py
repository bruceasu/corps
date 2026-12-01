"""Read-only session data passed to an interactive extension footer."""

import asyncio
import subprocess
from pathlib import Path
from types import MappingProxyType

from _runtime.model_catalog import rpc_models


def _git_branch():
    try:
        cwd = Path.cwd()
        for folder in (cwd, *cwd.parents):
            git = folder / ".git"
            if git.is_file():
                with git.open(encoding="utf-8") as marker:
                    pointer = marker.readline(4096).strip()
                if not pointer.startswith("gitdir: "):
                    return None
                git = folder / pointer[8:]
            elif not git.is_dir():
                continue
            head = git / "HEAD"
            if not head.is_file():
                return None
            with head.open(encoding="utf-8") as handle:
                ref = handle.readline(4096).strip()
            if not ref.startswith("ref: refs/heads/"):
                return "detached"
            branch = ref.removeprefix("ref: refs/heads/")
            if branch != ".invalid":
                return branch
            break
        else:
            return None
        # Reftable repositories keep a placeholder in HEAD. Let Git resolve it.
        result = subprocess.run(
            ["git", "--no-optional-locks", "symbolic-ref", "--quiet", "--short", "HEAD"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return result.stdout.strip()
    return "detached" if result.returncode == 1 else None


class FooterData:
    def __init__(self, cli, statuses, invalidate):
        self._cli = cli
        self._statuses = MappingProxyType(statuses)
        self._invalidate = invalidate
        self._count = None
        self._active_model = None
        self._branch = None
        self._listeners = {}
        self._watcher = None
        self._closed = False

    def get_extension_statuses(self):
        return self._statuses

    def get_available_provider_count(self):
        active_model = self._cli.provider, self._cli.model
        if self._count is None or active_model != self._active_model:
            models = rpc_models(*active_model)
            self._count = len({model["provider"] for model in models})
            self._active_model = active_model
        return self._count

    def _model_settings_changed(self):
        self._count = None

    def get_git_branch(self):
        if self._watcher is None and not self._closed:
            self._branch = _git_branch()
            self._watcher = asyncio.create_task(self._watch_branch())
        return self._branch

    def on_branch_change(self, callback):
        if not callable(callback):
            raise TypeError("Branch changes require a callback")
        if not self._closed:
            self.get_git_branch()
            self._listeners[callback] = None
        def unsubscribe():
            self._listeners.pop(callback, None)
        return unsubscribe

    async def _watch_branch(self):
        while not self._closed:
            await asyncio.sleep(1)
            branch = await asyncio.to_thread(_git_branch)
            if branch != self._branch and not self._closed:
                self._branch = branch
                for callback in list(self._listeners):
                    if callback in self._listeners:
                        try:
                            callback()
                        except Exception as error:
                            asyncio.get_running_loop().call_exception_handler(
                                {"message": "Footer branch callback failed", "exception": error})
                self._invalidate()

    def _close(self):
        self._closed = True
        self._listeners.clear()
        if self._watcher is not None:
            self._watcher.cancel()
