"""Run an explicit local RPC command with streaming output and process-tree cancellation."""

import codecs
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from threading import Lock


MAX_BYTES = 50 * 1024
MAX_LINES = 2000
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufff9-\ufffb]")


def bash_path(settings):
    if settings.get("shellPath"):
        return str(Path(settings["shellPath"]).expanduser().resolve(strict=True))
    if os.name == "nt":
        git = shutil.which("git.exe")
        if git:
            candidate = Path(git).resolve().parents[1] / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    elif Path("/bin/bash").is_file():
        return "/bin/bash"
    path = shutil.which("bash") or (shutil.which("sh") if os.name != "nt" else None)
    if not path:
        raise ValueError("Install Bash or configure shellPath in settings.json")
    return path


class BashCommand:
    def __init__(self):
        self.lock = Lock()
        self.process = None
        self.job = None
        self.cancelled = False

    def abort(self):
        with self.lock:
            self.cancelled = True
            if self.job is not None:
                import win32job
                win32job.TerminateJobObject(self.job, 1)
            elif self.process is not None and os.name != "nt":
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def _start(self, command, cwd, settings):
        shell = bash_path(settings)
        if settings.get("shellCommandPrefix"):
            command = settings["shellCommandPrefix"] + "\n" + command
        kwargs = {}
        if os.name == "nt":
            import win32job
            self.job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, info)
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            # Do not let the command start children until the shell belongs to the job.
            command = "IFS= read -r _ || exit 1\n" + command
        else:
            kwargs["start_new_session"] = True
        self.process = subprocess.Popen([shell, "-c", command], cwd=cwd, stdin=subprocess.PIPE if self.job else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **kwargs)
        if self.job is not None:
            win32job.AssignProcessToJobObject(self.job, int(self.process._handle))
            self.process.stdin.write(b"\n")
            self.process.stdin.close()

    def run(self, command, cwd, settings, update):
        log = None
        tail = b""
        complete = False
        raw_bytes = 0
        output_bytes = 0
        try:
            with self.lock:
                if self.cancelled:
                    return {"output": "", "truncated": False, "cancelled": True}
                self._start(command, cwd, settings)
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                chunk = self.process.stdout.read(16384)
                raw_bytes += len(chunk)
                text = CONTROLS.sub("", ANSI.sub("", decoder.decode(chunk, final=not chunk)).replace("\r", ""))
                if log is None and raw_bytes > MAX_BYTES:
                    log = tempfile.NamedTemporaryFile(prefix="corps-bash-", suffix=".log", delete=False)
                    log.write(tail)
                if text:
                    data = text.encode("utf-8")
                    output_bytes += len(data)
                    joined = tail + data
                    if log is None and (len(joined) > MAX_BYTES or joined.count(b"\n") + int(not joined.endswith(b"\n")) > MAX_LINES):
                        log = tempfile.NamedTemporaryFile(prefix="corps-bash-", suffix=".log", delete=False)
                        log.write(tail)
                    if log:
                        log.write(data)
                    tail = joined[-(MAX_BYTES + 16384):]
                    update(text)
                if not chunk:
                    break
            code = self.process.wait()
            with self.lock:
                line_count = tail.count(b"\n") + int(bool(tail) and not tail.endswith(b"\n"))
                result = {"cancelled": self.cancelled, "truncated": output_bytes > MAX_BYTES or line_count > MAX_LINES}
                if not self.cancelled:
                    result["exitCode"] = code
                self.process.stdout.close()
                self.process = None
            if log:
                result["fullOutputPath"] = log.name
            if result["truncated"]:
                # Keep whole trailing lines, except when the very last line exceeds the byte limit.
                lines = tail.removesuffix(b"\n").split(b"\n")[-MAX_LINES:]
                start = len(lines) - 1
                size = len(lines[start])
                while start > 0 and size + 1 + len(lines[start - 1]) <= MAX_BYTES:
                    start -= 1
                    size += 1 + len(lines[start])
                tail = b"\n".join(lines[start:])[-MAX_BYTES:]
            result["output"] = tail.decode("utf-8", errors="ignore")
            complete = True
            return result
        finally:
            with self.lock:
                if self.job is not None:
                    self.job.Close()
                    self.job = None
                if self.process is not None:
                    if self.process.stdin is not None:
                        self.process.stdin.close()
                    if os.name != "nt":
                        try:
                            os.killpg(self.process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        self.process.kill()
                    self.process.wait()
                    self.process.stdout.close()
                    self.process = None
            if log:
                log.close()
                if not complete:
                    Path(log.name).unlink(missing_ok=True)
