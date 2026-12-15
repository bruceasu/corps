"""Bounded model requests to a configured executable over stdio."""

import json
import os
import signal
import subprocess
import tempfile
import threading


def command_model(config, instruction, images, attempt):
    argv = config.get("command")
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 32
            or any(not isinstance(arg, str) or not arg or len(arg) > 4096 or "\x00" in arg for arg in argv)):
        raise RuntimeError("COMMAND_MODEL_UNCONFIGURED")
    if len(instruction) > 60_000:
        raise RuntimeError("MODEL_INPUT_BUDGET_EXCEEDED")
    cwd = config["cwd"]
    if not os.path.isabs(cwd):
        raise RuntimeError("COMMAND_MODEL_UNCONFIGURED")
    if os.path.dirname(argv[0]) and not os.path.isabs(argv[0]):
        argv = [os.path.join(cwd, argv[0]), *argv[1:]]
    payload = (json.dumps({"format": "aiw.private-model.images.v1", "instruction": instruction, "images": images},
                          ensure_ascii=False, separators=(",", ":")).encode() if images else instruction.encode())
    with tempfile.TemporaryFile() as output:
        job = None
        try:
            if os.name == "nt":
                import sys
                from .windows_process import WindowsJob

                job = WindowsJob()
                child = job.start(argv, cwd, None, bootstrap_python=sys._base_executable, stdout=output)
            else:
                child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL,
                                         shell=False, start_new_session=True)
        except BaseException as error:
            if job is not None:
                job.close()
            if isinstance(error, OSError):
                raise RuntimeError("COMMAND_MODEL_START_FAILED") from None
            raise

        stop_lock = threading.Lock()
        stopped = False

        def stop():
            nonlocal stopped
            with stop_lock:
                if stopped:
                    return
                stopped = True
                if job is not None:
                    job.close()
                else:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

        attempt.add_cancel_callback(stop)
        try:
            data = payload
            while True:
                try:
                    child.communicate(data, timeout=min(0.1, attempt.remaining()))
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    if output.tell() > 64_000:
                        raise RuntimeError("COMMAND_MODEL_FAILED") from None
            attempt.check()
            if child.returncode != 0 or output.tell() > 64_000:
                raise RuntimeError("COMMAND_MODEL_FAILED")
            output.seek(0)
            reply = output.read(64_001).decode("utf-8")
            if not reply.strip() or len(reply) > 16_000:
                raise RuntimeError("COMMAND_MODEL_INVALID_REPLY")
            return reply
        except UnicodeError:
            raise RuntimeError("COMMAND_MODEL_INVALID_REPLY") from None
        finally:
            attempt.remove_cancel_callback(stop)
            stop()
            child.wait()


