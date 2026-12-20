"""Docker-backed role workspaces and immutable, recipient-scoped handoffs.

The Docker daemon and this state directory must be trusted and host-controlled.
The sandbox is a resource boundary, not a guarantee against container escapes.
"""
from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from .atomic_move import move_artifact_directory
from .validation_runner import MAX_EXPORT_BYTES, MAX_EXPORTS, png_structure_valid, validate_exports
from .validation_tools import VALIDATION_RUNNER, decode_process_receipt, execution_failure, validation_receipt

READ_WORKSPACE_FILE = """\
import base64
import os
import stat
import sys

parts = sys.argv[1].split("/")
directory = os.open("/workspace", os.O_RDONLY | os.O_DIRECTORY)
try:
    for part in parts[:-1]:
        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        os.close(directory)
        directory = child
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(parts[-1], flags, dir_fd=directory), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("not a regular file")
        maximum = int(sys.argv[2])
        data = source.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError("file exceeds the publish limit")
    sys.stdout.write(base64.b64encode(data).decode("ascii"))
finally:
    os.close(directory)
"""

MUTATE_WORKSPACE_FILE = """\
import fcntl, hashlib, json, os, stat, sys
parts = sys.argv[1].split('/')
action = sys.argv[2]
writing = action in ('create', 'update', 'patch')
data = sys.stdin.buffer.read(1048577) if writing else b''
if len(data) > 1048576:
    raise ValueError('file too large')
if writing and len(data) != int(sys.argv[3]):
    raise ValueError('incomplete input')
directory = os.open('/workspace', os.O_RDONLY | os.O_DIRECTORY)
temp = None
try:
    for part in parts[:-1]:
        if action == 'create':
            try: os.mkdir(part, dir_fd=directory)
            except FileExistsError: pass
        try:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            if action == 'cleanup': sys.exit(0)
            raise
        os.close(directory)
        directory = child
    # Serialize cooperating workspace mutations through the parent directory.
    fcntl.flock(directory, fcntl.LOCK_EX)
    target = parts[-1]
    if action in ('update', 'delete', 'patch'):
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            if action in ('update', 'patch'): sys.exit(42)
            raise
        with os.fdopen(fd, 'rb') as source:
            original_stat = os.fstat(source.fileno())
            if not stat.S_ISREG(original_stat.st_mode): raise ValueError('not a regular file')
            if action == 'update' and original_stat.st_size == len(data) and source.read(len(data) + 1) == data:
                print('unchanged')
                sys.exit(0)
            if action == 'patch':
                original = source.read(1048577)
                if len(original) > 1048576: sys.exit(45)
                request = json.loads(data)
                previous_sha256 = hashlib.sha256(original).hexdigest()
                if request['expected_sha256'] and request['expected_sha256'] != previous_sha256: sys.exit(43)
                try: text = original.decode('utf-8')
                except UnicodeError: sys.exit(46)
                if request['operation'] == 'append':
                    edited = text + request['new_text']
                else:
                    old = request['old_text']
                    index = text.find(old)
                    if index < 0 or text.find(old, index + 1) >= 0: sys.exit(44)
                    edited = text[:index] + request['new_text'] + text[index + len(old):]
                data = edited.encode('utf-8')
                if len(data) > 1048576: sys.exit(45)
                receipt = {'previous_sha256': previous_sha256, 'sha256': hashlib.sha256(data).hexdigest(),
                           'changed': data != original}
                if not receipt['changed']:
                    print(json.dumps(receipt))
                    sys.exit(0)
    if action == 'cleanup':
        try: os.unlink(sys.argv[3], dir_fd=directory)
        except FileNotFoundError: pass
    elif action == 'delete':
        os.unlink(target, dir_fd=directory)
    else:
        temp = sys.argv[4]
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            if action == 'patch':
                os.fchmod(output.fileno(), stat.S_IMODE(original_stat.st_mode) & 0o777)
                output.flush()
                os.fsync(output.fileno())
        if action == 'create':
            try:
                os.link(temp, target, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                sys.exit(41)
            os.unlink(temp, dir_fd=directory)
        else:
            if action == 'patch':
                # Detect intervening edits by commands that do not take our lock.
                current = os.stat(target, dir_fd=directory, follow_symlinks=False)
                if any(getattr(current, field) != getattr(original_stat, field) for field in
                       ('st_dev', 'st_ino', 'st_size', 'st_mode', 'st_mtime_ns', 'st_ctime_ns')):
                    sys.exit(43)
            os.replace(temp, target, src_dir_fd=directory, dst_dir_fd=directory)
        temp = None
        if action == 'patch': print(json.dumps(receipt))
        if action == 'update': print('changed')
finally:
    if temp is not None:
        try: os.unlink(temp, dir_fd=directory)
        except FileNotFoundError: pass
    os.close(directory)
"""


class SandboxError(RuntimeError):
    """The sandbox could not safely perform the requested operation."""


class SandboxCleanupError(SandboxError):
    """The daemon did not confirm cleanup of an owned resource."""


class SandboxCancelled(SandboxError):
    """The caller cancelled execution and the owned container was reclaimed."""


# asyncio.to_thread copies this context; concurrent calls each have their own event.
sandbox_cancellation: ContextVar[threading.Event | None] = ContextVar("sandbox_cancellation", default=None)


async def container_call(function, *args, check_scope=None, **kwargs):
    """Signal this invocation on cancellation and join its worker before returning."""
    cancellation = threading.Event()
    token = sandbox_cancellation.set(cancellation)
    try:
        worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    finally:
        sandbox_cancellation.reset(token)
    try:
        while not worker.done():
            await asyncio.wait({worker}, timeout=0.1)
            if check_scope is not None:
                check_scope()
    except BaseException:
        cancellation.set()
        # Repeated Task.cancel() must never detach the still-running thread.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        try:
            result = worker.result()
            if isinstance(result, dict) and result.get("cleanup_error"):
                logging.getLogger(__name__).error("Cancelled sandbox cleanup failed: %s", result["cleanup_error"])
        except (SandboxCancelled, asyncio.CancelledError):
            pass
        except Exception:
            logging.getLogger(__name__).exception("Sandbox execution failed while reclaiming a cancelled call")
        raise
    return worker.result()

class DockerSandbox:
    ROLES = frozenset({"developer", "tester"})
    MAX_FILE = 1024 * 1024
    MAX_OUTPUT = 64 * 1024
    VALIDATION_TIMEOUT = 70
    VALIDATION_COMMAND_TIMEOUT = 60
    ID_RE = re.compile(r"^[a-f0-9]{32}$")
    WORKSPACE_RE = re.compile(r"ws-[a-f0-9]{32}")

    def __init__(self, state_dir: Path, image: str = "collaboration-sandbox:local", timeout: float = 20,
                 *, browser_image: str | None = None):
        if timeout <= 0:
            raise SandboxError("timeout must be positive")
        self.state_dir = Path(state_dir).resolve()
        self.image = image
        self.browser_image = browser_image or None
        self.timeout = timeout
        self.prefix = "collab-" + hashlib.sha256(str(self.state_dir).encode()).hexdigest()[:20]
        try:
            (self.state_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SandboxError(f"cannot initialize state directory: {exc}") from exc

    @classmethod
    def _role(cls, role: str) -> str:
        if not isinstance(role, str) or (role not in cls.ROLES and not cls.WORKSPACE_RE.fullmatch(role)):
            raise SandboxError("invalid role or workspace ID")
        return role

    @staticmethod
    def _path(path: str) -> str:
        if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
            raise SandboxError("path must be a relative POSIX path")
        p = PurePosixPath(path)
        if p.is_absolute() or any(x in ("", ".", "..") for x in path.split("/")):
            raise SandboxError("path must stay inside the workspace")
        return str(p)

    def _volume(self, role: str) -> str:
        return f"{self.prefix}-{self._role(role)}"

    def _artifacts(self) -> list[dict[str, Any]]:
        result = []
        root = self.state_dir / "artifacts"
        try:
            for directory in sorted(root.iterdir()):
                if not directory.is_dir() or directory.is_symlink() or not self.ID_RE.fullmatch(directory.name):
                    continue
                metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
                if metadata.get("id") != directory.name:
                    raise SandboxError("artifact metadata mismatch")
                result.append(metadata)
        except (OSError, ValueError, TypeError) as exc:
            raise SandboxError(f"cannot read artifact metadata: {exc}") from exc
        return result

    def list_artifacts(self, role: str) -> list[dict]:
        self._role(role)
        return [dict(a) for a in self._artifacts() if a.get("recipient") == role]

    def _base(self, role: str, name: str, readonly_workspace: bool,
              inputs: dict[str, Path] | None = None, *, ephemeral_workspace: bool = False,
              browser: bool = False, validation_volume: str | None = None) -> list[str]:
        if browser and (not ephemeral_workspace or not self.browser_image):
            raise SandboxError("browser image requires an explicitly configured disposable validation")
        workspace = f"type=volume,source={self._volume(role)},target=/workspace"
        if readonly_workspace:
            workspace += ",readonly"
        args = ["docker", "run", "--pull=never", "--rm", "--name", name, "--network", "none",
                "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "96" if browser else "64", "--memory", "256m", "--cpus", "1", "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m", "--workdir", "/workspace"]
        if validation_volume:
            # Only the trusted preparation phase writes to the fresh volume. The
            # command gets a kernel-enforced read-only tree (including its paths).
            workspace = f"type=volume,source={validation_volume},target=/workspace"
            if readonly_workspace:
                workspace += ",readonly"
                args += ["--tmpfs", "/scratch:rw,exec,nosuid,nodev,size=32m,uid=10001,gid=10001,mode=0700",
                         "--env", "HOME=/scratch", "--env", "PYTHONDONTWRITEBYTECODE=1"]
            args += ["--mount", workspace]
        elif ephemeral_workspace:
            args += ["--tmpfs", "/workspace:rw,exec,nosuid,nodev,size=32m,uid=10001,gid=10001,mode=0700"]
        else:
            args += ["--mount", workspace]
        if inputs is not None:
            if not isinstance(inputs, dict):
                raise SandboxError("inputs must be a mapping")
            for artifact_id, source in inputs.items():
                if not isinstance(artifact_id, str) or not self.ID_RE.fullmatch(artifact_id):
                    raise SandboxError("invalid input version ID")
                try:
                    file_path = Path(source).resolve(strict=True)
                    if not file_path.is_file() or ',' in str(file_path):
                        raise ValueError
                except (OSError, TypeError, ValueError):
                    raise SandboxError("invalid input file") from None
                args += ["--mount", f"type=bind,source={file_path},target=/inputs/{artifact_id}/artifact,readonly"]
        elif not readonly_workspace:
            for artifact in self.list_artifacts(role):
                artifact_id = artifact["id"]
                directory = (self.state_dir / "artifacts" / artifact_id / "content").resolve()
                # --mount requires an absolute daemon-visible path; Docker Desktop translates Windows paths.
                if "," in str(directory):
                    raise SandboxError("state directory path cannot contain a comma")
                args += ["--mount", f"type=bind,source={directory},target=/inputs/{artifact_id},readonly"]
        return args

    @staticmethod
    def _create_for_validation(args, deadline):
        """A late create reply can identify a container for cleanup, never for start."""
        expired = False
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as cli:
            try:
                output, error = cli.communicate(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                expired = True
                # Do not kill the CLI before it can report the immutable ID.
                # The command is already disallowed. Only cleanup can follow.
                try:
                    output, error = cli.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    cli.kill()
                    cli.communicate()
                    raise
                # A delayed CLI failure or a truncated response cannot establish
                # whether the daemon accepted creation. Reconcile by label and
                # retain the original timeout even if the scan is empty.
                if cli.returncode or not re.fullmatch(rb"[0-9a-f]{64}", output.strip()):
                    raise
            return subprocess.CompletedProcess(args, cli.returncode, output, error), expired

    def _execute(
        self, role: str, command: list[str], *, readonly_workspace: bool = False,
        output_limit: int | None = None, inputs: dict[str, Path] | None = None,
        stdin_data: bytes | None = None, measure_timings: bool = False,
        validation: bool = False, browser: bool = False, image_id: str | None = None,
        validation_volume: str | None = None, deadline: float | None = None,
    ) -> dict:
        started = time.perf_counter() if measure_timings else None
        self._role(role)
        name = self.prefix + "-run-" + uuid.uuid4().hex
        if browser and not validation:
            raise SandboxError("browser execution requires a disposable validation")
        if validation:
            if inputs is None:
                raise SandboxError("validation must supply an explicit input set")
            args = self._base(role, name, readonly_workspace, inputs, ephemeral_workspace=True, browser=browser,
                              validation_volume=validation_volume)
        else:
            args = self._base(role, name, readonly_workspace, inputs)
        if stdin_data is not None:
            args.append("-i")
        args += [image_id or (self.browser_image if browser else self.image)] + command
        limit = output_limit if output_limit is not None else self.MAX_OUTPUT
        out_buffer, err_buffer = bytearray(), bytearray()
        def drain(stream, buffer, cap):
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if len(buffer) <= cap:
                    buffer.extend(chunk[:cap + 1 - len(buffer)])

        cancellation = sandbox_cancellation.get()
        if cancellation is not None and cancellation.is_set():
            raise SandboxCancelled("sandbox execution cancelled before container creation")
        deadline = deadline if deadline is not None else time.monotonic() + (
            self.VALIDATION_TIMEOUT if validation else self.timeout)
        process_started = time.perf_counter() if measure_timings else None
        process = None
        workers = []
        container_id = None
        timed_out = False
        cancelled = False
        cleanup_error = None
        execution_error = None
        returncode = 125
        # Create first, then start by immutable container ID. Cancellation during
        # creation waits for its outcome, so start cannot race a name-based rm.
        args[1] = "create"
        args[2:2] = ["--label", f"collaboration.run={name}"]
        try:
            # Cold validation images can take longer than a normal CLI call.
            # Preparation and execution share one deadline, including creation.
            if validation:
                if time.monotonic() >= deadline:
                    return {"exit_code": 125, "stdout": "", "stderr": "", "timed_out": True, "process_started": False}
                created, timed_out = self._create_for_validation(args, deadline)
            else:
                created = subprocess.run(args, capture_output=True, timeout=10, check=False)
            if created.returncode:
                err_buffer.extend(created.stderr[:self.MAX_OUTPUT + 1])
                if not self._remove_pending_creation(name):
                    cleanup_error = "Docker did not confirm removal after container creation failure"
            else:
                container_id = created.stdout.decode("ascii").strip()
                if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                    container_id = None
                    raise SandboxError("Docker did not return a valid container identity")
                cancelled = cancellation is not None and cancellation.is_set()
                timed_out = not cancelled and (timed_out or time.monotonic() >= deadline)
                if not cancelled and not timed_out:
                    attach = ["docker", "start", "-a"]
                    if stdin_data is not None:
                        attach.append("-i")
                    process = subprocess.Popen([*attach, container_id], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL)
                    workers = [
                        threading.Thread(target=drain, args=(process.stdout, out_buffer, limit), daemon=True),
                        threading.Thread(target=drain, args=(process.stderr, err_buffer, self.MAX_OUTPUT), daemon=True),
                    ]
                    for worker in workers:
                        worker.start()
                    if stdin_data is not None:
                        def send_input():
                            try:
                                with process.stdin as stream:
                                    stream.write(stdin_data)
                            except (BrokenPipeError, OSError):
                                pass
                        writer = threading.Thread(target=send_input, daemon=True)
                        workers.append(writer)
                        writer.start()
                    while process.poll() is None:
                        cancelled = cancellation is not None and cancellation.is_set()
                        timed_out = not cancelled and time.monotonic() >= deadline
                        if cancelled or timed_out:
                            break
                        try:
                            process.wait(timeout=min(0.1, max(0, deadline - time.monotonic())))
                        except subprocess.TimeoutExpired:
                            pass
        except subprocess.TimeoutExpired:
            # Creation may have reached the daemon despite an unresponsive CLI.
            # Reconcile only our unique label, and report the uncertain startup.
            self._remove_pending_creation(name)
            # A timed-out daemon request can complete after the label scan.
            cleanup_error = "Docker container creation timed out; final cleanup could not be confirmed"
            timed_out = True
        except (OSError, SandboxError, UnicodeError) as exc:
            execution_error = exc
            if container_id is None and not self._remove_pending_creation(name):
                cleanup_error = "Docker did not confirm removal after container creation failure"
        finally:
            process_elapsed = time.perf_counter() - process_started if measure_timings else None
            if container_id is not None and not self._remove_container(container_id):
                cleanup_error = "Docker did not confirm removal of the container"
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                returncode = process.returncode
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=2)
        if cancellation is not None and cancellation.is_set():
            if cleanup_error:
                raise SandboxCleanupError(cleanup_error)
            raise SandboxCancelled("sandbox execution cancelled")
        if execution_error:
            if cleanup_error:
                raise SandboxCleanupError(cleanup_error) from execution_error
            raise SandboxError(f"unable to run Docker: {execution_error}") from execution_error
        out, err = bytes(out_buffer), bytes(err_buffer)
        decode = lambda b, n: b[:n].decode("utf-8", "replace") + ("\n[output truncated]" if len(b) > n else "")
        result = {"exit_code": returncode, "stdout": decode(out, limit),
                  "stderr": decode(err, self.MAX_OUTPUT), "timed_out": timed_out}
        if validation and timed_out and process is None:
            result["process_started"] = False
        if measure_timings:
            result["timings"] = {"wall_seconds": time.perf_counter() - started,
                                 "docker_cli_seconds": process_elapsed}
        if cleanup_error:
            result["cleanup_error"] = cleanup_error
        if not validation and not timed_out and returncode in (125, 126, 127):
            message = f"Docker or command startup failed (exit {returncode}): {result['stderr'][:2048]}"
            if returncode == 127 and "curl: not found" in result["stderr"]:
                message += "\nUse Python urllib.request to test a server inside the sandbox. For web sources, use search_web and read_source."
            if returncode == 127 and "unzip" in result["stderr"]:
                message += "\nUse Python zipfile or verify_package for an authorized ZIP."
            if returncode == 126:
                message += "\nCheck script permissions and interpreter. /tmp is noexec; use a workspace-relative script."
            raise SandboxError(message)
        return result

    @staticmethod
    def _remove_container(container_id):
        for attempt in range(4):
            try:
                result = subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return False
            error = result.stderr.lower()
            if not result.returncode or b"no such container" in error:
                return True
            if b"removal" not in error or b"progress" not in error:
                return False
            time.sleep(0.1)
        return False

    @classmethod
    def _remove_pending_creation(cls, name):
        # No name-based force deletion: only IDs bearing our generated label
        # can be removed when creation returned no identity.
        for _ in range(3):
            try:
                result = subprocess.run(["docker", "ps", "-aq", "--no-trunc", "--filter",
                                         f"label=collaboration.run={name}"], capture_output=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return False
            if result.returncode:
                return False
            ids = result.stdout.decode("ascii", "replace").split()
            if any(not re.fullmatch(r"[0-9a-f]{64}", identity) for identity in ids):
                return False
            if not all(cls._remove_container(identity) for identity in ids):
                return False
            time.sleep(0.2)
        return True

    def run(self, role: str, command: str, *, inputs: dict[str, Path] | None = None,
            measure_timings: bool = False) -> dict:
        """Optionally report host wall time and Docker CLI process elapsed time.

        CLI elapsed time includes startup and is not container lifecycle time.
        Wall time also includes timeout cleanup and output collection.
        """
        self._role(role)
        if not isinstance(command, str) or not command or "\x00" in command:
            raise SandboxError("command must be a nonempty string")
        result = self._execute(role, ["/bin/sh", "-c", command], inputs=inputs,
                               measure_timings=measure_timings)
        # A later shell command may mask a failed input read with exit code zero.
        missing_input = any("/inputs/" in line and "no such file" in line.lower()
                            for stream in ("stderr", "stdout") for line in result[stream].splitlines())
        if result["exit_code"] != 0 or missing_input:
            guidance = []
            if missing_input or "/inputs" in command:
                guidance.append("Each run_command mounts only its own artifact_version_ids at /inputs/<version_id>/artifact "
                                "(literal filename, no extension even for ZIPs). "
                                "Copy exact IDs from get_current_work or list_artifacts on every call. "
                                "Use read_artifact for text or run_validation for relative input paths.")
            if "/tmp" in command:
                guidance.append("Each command has a fresh noexec /tmp. Put files needed by subsequent commands in the private workspace.")
            if "bad substitution" in result["stderr"].lower():
                guidance.append("The command shell is /bin/sh. Use POSIX shell syntax or a Python script.")
            if "permission denied" in result["stderr"].lower():
                guidance.append("Check the file owner, execute permission, interpreter and noexec /tmp mount.")
            if result["timed_out"]:
                guidance.append("Ordinary commands have a 20-second limit. Use run_validation for declared integration checks.")
            if guidance:
                result["next_action"] = " ".join(guidance)
        return result

    @staticmethod
    def _validation_image_id(image):
        # Inspect locally, then run that digest even if a mutable image tag changes.
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", "--", image],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SandboxError("could not resolve the validation image") from None
        image_id = result.stdout.strip()
        if result.returncode or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise SandboxError("validation image is unavailable")
        return image_id

    @staticmethod
    def _validation_phase_result(execution):
        if execution["timed_out"]:
            result = execution_failure("timed_out", timed_out=True, process_started=execution.get("process_started"),
                                       error="validation container exceeded the hard deadline")
        elif execution["exit_code"] != 0:
            startup = execution["exit_code"] in (125, 126, 127)
            result = execution_failure("startup_failed" if startup else "execution_error",
                                       process_started=False if startup else None,
                                       error="validation container did not return a process receipt")
            result["docker_exit_code"] = execution["exit_code"]
        else:
            try:
                result = decode_process_receipt(execution["stdout"])
            except (ValueError, RecursionError):
                result = execution_failure("execution_error", error="invalid or incomplete validation process receipt")
        if "cleanup_error" in execution:
            result["cleanup_error"] = execution["cleanup_error"]
        return result

    @staticmethod
    def _remove_validation_volume(volume):
        try:
            removed = subprocess.run(["docker", "volume", "rm", volume], capture_output=True, timeout=10, check=False)
            return not removed.returncode or b"no such volume" in removed.stderr.lower()
        except (OSError, subprocess.TimeoutExpired):
            return False

    def run_validation(self, role: str, *, inputs: dict[str, Path], manifest: list[dict], command: str | None,
                       mode: str, assertion_ids: list[str], expected_exit_codes: list[int],
                       package: dict | None = None, browser: bool = False, exports: list[str] | None = None) -> dict:
        """Prepare exact inputs, then execute against the immutable disposable tree."""
        self._role(role)
        exports = validate_exports(list(exports or ()))
        if exports and (package is not None or command is None):
            raise SandboxError("Only run_validation commands support exports")
        if browser and not self.browser_image:
            raise SandboxError("No browser image is configured. Use an offline HTTP check and disclose any UI gaps.")
        deadline = time.monotonic() + self.VALIDATION_TIMEOUT
        volume = self.prefix + "-validation-" + uuid.uuid4().hex
        image_id = None
        request = {"inputs": manifest, "package": package, "command": command, "mode": mode,
                   "command_timeout": self.VALIDATION_COMMAND_TIMEOUT}

        def phase(operation):
            # Only the trusted runner's transport grows. Command stdout/stderr keep their 64 KiB limits.
            payload = {**request, "phase": operation}
            limit = 1024 * 1024
            if exports and operation == "execute":
                payload["exports"] = exports
                limit += 4 * (MAX_EXPORT_BYTES // 3 + MAX_EXPORTS)
            execution = self._execute(role, ["python3", "-I", "-c", VALIDATION_RUNNER], inputs=inputs,
                                      stdin_data=json.dumps(payload).encode("utf-8"),
                                      validation=True, browser=browser, image_id=image_id, output_limit=limit,
                                      validation_volume=volume, readonly_workspace=operation == "execute",
                                      deadline=deadline)
            return self._validation_phase_result(execution)

        try:
            image_id = self._validation_image_id(self.browser_image if browser else self.image)
            result = phase("prepare")
            if (command is not None and result["execution_status"] == "not_requested"
                    and result["inputs_verified"] and result["inputs_unchanged"]
                    and (package is None or result.get("package_verified")) and not result.get("cleanup_error")):
                prepared = result
                result = phase("execute")
                if package is not None:
                    result.update(package_verified=True, package_files=prepared["package_files"])
        except SandboxCancelled:
            raise
        except SandboxCleanupError as exc:
            result = execution_failure("execution_error", error="validation container cleanup failed")
            result["cleanup_error"] = str(exc)
        except SandboxError:
            result = execution_failure("startup_failed", process_started=False, error="could not start the validation container")
        finally:
            cleaned = self._remove_validation_volume(volume)
            cancellation = sandbox_cancellation.get()
            if not cleaned and cancellation is not None and cancellation.is_set():
                raise SandboxCleanupError("Docker did not confirm removal of the validation volume")
        if cancellation is not None and cancellation.is_set():
            if result.get("cleanup_error"):
                raise SandboxCleanupError(result["cleanup_error"])
            raise SandboxCancelled("sandbox validation cancelled")
        if not cleaned:
            result["cleanup_error"] = "Docker did not confirm removal of the validation volume"
        transfers = result.pop("_export_data", None)
        result.update(image_id=image_id, browser=browser)
        receipt = validation_receipt(result, inputs=manifest, package=package, command=command, mode=mode,
                                     assertion_ids=assertion_ids, expected_exit_codes=expected_exit_codes,
                                     image=self.browser_image if browser else self.image, timeout=self.VALIDATION_TIMEOUT)
        if exports:
            if (result["execution_status"] != "exited" or not result["process_started"] or result["timed_out"]
                    or not result["inputs_verified"] or not result["inputs_unchanged"] or result.get("cleanup_error")):
                transfers = None
            saved = self._save_exports(role, exports, transfers)
            receipt["exports"] = saved
            receipt["exports_complete"] = all(item["status"] in ("saved", "reused") for item in saved)
            if not receipt["exports_complete"]:
                guidance = ("Check each export status. Write missing PNGs under /scratch at the declared paths, "
                            "use fresh names for conflicts and publish only saved/reused files.")
                receipt["next_action"] = " ".join(filter(None, [receipt.get("next_action"), guidance]))
        return receipt

    def _save_exports(self, role, paths, transfers):
        """Persist only requested images in the caller's workspace. Never return the binary transport."""
        if not isinstance(transfers, list) or len(transfers) != len(paths):
            return [{"path": path, "status": "unavailable"} for path in paths]
        results, remaining = [], MAX_EXPORT_BYTES
        for path, item in zip(paths, transfers):
            record = {"path": path, "status": "invalid_transfer"}
            results.append(record)
            if not isinstance(item, dict):
                continue
            if item.get("status") in ("missing", "unsafe", "invalid_png", "too_large", "total_limit"):
                record["status"] = item["status"]
                continue
            if item.keys() != {"data"} or not isinstance(item["data"], str):
                continue
            try:
                data = base64.b64decode(item["data"], validate=True)
            except ValueError:
                continue
            if len(data) > min(remaining, self.MAX_FILE) or not png_structure_valid(data):
                continue
            remaining -= len(data)
            try:
                try:
                    self.write_bytes(role, path, data, mode="create")
                    status = "saved"
                except SandboxError as exc:
                    if str(exc) != "workspace file already exists":
                        raise
                    if self.read_bytes(role, path) != data:
                        record["status"] = "conflict"
                        continue
                    status = "reused"
            except (SandboxCancelled, SandboxCleanupError):
                raise
            except SandboxError:
                record["status"] = "write_failed"
                continue
            record.update(status=status, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        return results

    def read_bytes(self, workspace_id: str, path: str) -> bytes:
        relative = self._path(path)
        result = self._execute(workspace_id, ["python3", "-I", "-c", READ_WORKSPACE_FILE,
                                              relative, str(self.MAX_FILE)],
                               readonly_workspace=True, inputs={},
                               output_limit=((self.MAX_FILE + 2) // 3) * 4 + 8)
        if result.get("cleanup_error"):
            raise SandboxCleanupError(result["cleanup_error"])
        if result["timed_out"] or result["exit_code"] != 0:
            raise SandboxError("cannot read workspace file")
        try:
            data = base64.b64decode(result["stdout"], validate=True)
        except ValueError:
            raise SandboxError("invalid file transfer") from None
        if len(data) > self.MAX_FILE:
            raise SandboxError("file too large")
        return data

    def _workspace_mutation(self, workspace_id, script, action, size, temp, content, description):
        def cleanup(reason):
            # A cancelled user call may only run this trusted, narrowly scoped
            # cleanup after its original container has been removed.
            token = sandbox_cancellation.set(None)
            try:
                result = self._execute(workspace_id, [*script, "cleanup", temp], inputs={})
                if result["exit_code"] != 0 or result["timed_out"] or result.get("cleanup_error"):
                    raise SandboxCleanupError("temporary file cleanup not confirmed")
            except SandboxError:
                raise SandboxCleanupError(f"workspace {description} {reason}; temporary file cleanup not confirmed") from None
            finally:
                sandbox_cancellation.reset(token)

        try:
            result = self._execute(workspace_id, [*script, action, str(size), temp], inputs={}, stdin_data=content)
        except SandboxCancelled:
            cleanup("cancelled")
            raise
        if result.get("cleanup_error"):
            raise SandboxCleanupError(result["cleanup_error"])
        if result["timed_out"]:
            cleanup("timed out")
            raise SandboxError(f"workspace {description} timed out")
        return result

    def write_bytes(self, workspace_id: str, path: str, content: bytes, *, mode: str) -> bool:
        """Compare and update under the same workspace lock. Return whether the bytes changed."""
        if not isinstance(content, bytes) or len(content) > self.MAX_FILE:
            raise SandboxError("content must be bytes at most 1 MiB")
        if mode not in ("create", "update"):
            raise SandboxError("mode must be create or update")
        relative = self._path(path)
        temp = ".collab-write-" + uuid.uuid4().hex
        script = ["python3", "-I", "-c", MUTATE_WORKSPACE_FILE, relative]
        result = self._workspace_mutation(workspace_id, script, mode, len(content), temp, content, "write")
        if result["exit_code"] != 0:
            if mode == "create" and result["exit_code"] == 41:
                raise SandboxError("workspace file already exists")
            if mode == "update" and result["exit_code"] == 42:
                raise SandboxError("workspace file not found")
            raise SandboxError("cannot write workspace file")
        if mode == "create":
            return True
        outcome = result["stdout"].strip()
        if outcome not in ("changed", "unchanged"):
            raise SandboxError("invalid workspace update receipt")
        return outcome == "changed"

    def apply_patch(self, workspace_id: str, path: str, *, operation: str, old_text: str | None,
                    new_text: str, expected_sha256: str | None) -> dict:
        relative = self._path(path)
        if not isinstance(new_text, str) or len(new_text) > 12_000:
            raise SandboxError("patch new_text is limited to 12,000 characters")
        if expected_sha256 is not None and (not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)):
            raise SandboxError("invalid expected_sha256")
        if operation == "replace":
            if not isinstance(old_text, str) or not old_text or len(old_text) > 12_000:
                raise SandboxError("replace requires a nonempty exact old_text of at most 12,000 characters")
        elif operation == "append":
            if old_text is not None or not expected_sha256 or not new_text:
                raise SandboxError("append requires the current SHA-256 and nonempty new_text")
        else:
            raise SandboxError("operation must be replace or append")
        request = json.dumps({"operation": operation, "old_text": old_text, "new_text": new_text,
                              "expected_sha256": expected_sha256}).encode("utf-8")
        temp = ".collab-write-" + uuid.uuid4().hex
        script = ["python3", "-I", "-c", MUTATE_WORKSPACE_FILE, relative]
        result = self._workspace_mutation(workspace_id, script, "patch", len(request), temp, request, "patch")
        if result["exit_code"] != 0:
            raise SandboxError({42: "workspace file not found", 43: "workspace file hash conflict",
                                44: "old_text must occur exactly once", 45: "file exceeds 1 MiB",
                                46: "workspace file is not UTF-8"}.get(result["exit_code"], "cannot patch workspace file"))
        try:
            receipt = json.loads(result["stdout"])
            if (not isinstance(receipt, dict) or receipt.keys() != {"previous_sha256", "sha256", "changed"}
                    or type(receipt["changed"]) is not bool
                    or any(not isinstance(receipt[key], str) or not re.fullmatch(r"[a-f0-9]{64}", receipt[key])
                           for key in ("previous_sha256", "sha256"))):
                raise ValueError
        except (ValueError, RecursionError):
            raise SandboxError("invalid workspace patch receipt; read the file to verify its current hash") from None
        return {"path": relative, **receipt}

    def delete_file(self, workspace_id: str, path: str) -> None:
        result = self._execute(workspace_id, ["python3", "-I", "-c", MUTATE_WORKSPACE_FILE,
                                              self._path(path), "delete"], inputs={})
        if result.get("cleanup_error"):
            raise SandboxCleanupError(result["cleanup_error"])
        if result["timed_out"] or result["exit_code"] != 0:
            raise SandboxError("cannot delete workspace file")

    def probe_environment(self, *, browser=False):
        """Host-only readiness check. Never interpret container output as a daemon outage."""
        image = self.browser_image if browser else self.image
        if browser and not image:
            # No configured browser is a capability choice, not a broken daemon.
            return None
        try:
            self._validation_image_id(image)
            return None
        except SandboxError:
            pass
        try:
            result = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=4)
        except OSError:
            return "docker_cli"
        except subprocess.TimeoutExpired:
            return "docker"
        if result.returncode or not result.stdout.strip():
            return "docker"
        return "browser_image" if browser else "sandbox_image"

    def prepare(self, workspace_id: str) -> None:
        """Mount a workspace and verify the container user can write to it.

        Docker reuses the named volume on subsequent calls. The temporary probe
        is removed before the container exits and is not a draft artifact.
        """
        if not isinstance(workspace_id, str) or not self.WORKSPACE_RE.fullmatch(workspace_id):
            raise SandboxError("invalid workspace ID")
        result = self._execute(workspace_id, [
            "python3", "-I", "-c",
            "import tempfile; f = tempfile.TemporaryFile(dir='/workspace'); f.write(b'probe'); f.close()",
        ])
        if result.get("cleanup_error"):
            raise SandboxCleanupError(result["cleanup_error"])
        if result["timed_out"] or result["exit_code"] != 0:
            raise SandboxError("cannot prepare workspace: " + (result["stderr"][:2048] or "execution failed or timed out"))

    def publish(self, role: str, path: str, recipient: str) -> dict:
        self._role(role)
        self._role(recipient)
        relative = self._path(path)
        # Isolated Python ignores modules supplied by the workspace.
        result = self._execute(
            role, ["python3", "-I", "-c", READ_WORKSPACE_FILE, relative, str(self.MAX_FILE)],
            readonly_workspace=True, output_limit=((self.MAX_FILE + 2) // 3) * 4 + 8,
        )
        if result.get("cleanup_error"):
            raise SandboxCleanupError(result["cleanup_error"])
        if result["timed_out"] or result["exit_code"] != 0:
            raise SandboxError(f"cannot publish file: {result['stderr'][:2048] or 'execution timed out'}")
        try:
            content = base64.b64decode(result["stdout"], validate=True)
        except ValueError as exc:
            raise SandboxError("invalid file transfer") from exc
        if len(content) > self.MAX_FILE:
            raise SandboxError("file too large")
        artifact_id = uuid.uuid4().hex
        artifacts_root = self.state_dir / "artifacts"
        metadata = {"id": artifact_id, "author": role, "recipient": recipient,
                    "path": f"/inputs/{artifact_id}/artifact", "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content)}
        try:
            with tempfile.TemporaryDirectory(dir=artifacts_root) as temp_dir:
                staged = Path(temp_dir)
                exposed = staged / "content"
                exposed.mkdir(parents=True)
                (exposed / "artifact").write_bytes(content)
                (staged / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
                move_artifact_directory(staged, artifacts_root / artifact_id)
        except OSError:
            raise SandboxError("cannot store artifact") from None
        return dict(metadata)

    def cleanup(self, *workspace_ids: str) -> None:
        """Remove specified workspace volumes, or only demo volumes if omitted."""
        for workspace_id in workspace_ids:
            if not isinstance(workspace_id, str) or not self.WORKSPACE_RE.fullmatch(workspace_id):
                raise SandboxError("invalid workspace ID")
        for role in sorted(set(workspace_ids) if workspace_ids else self.ROLES):
            try:
                result = subprocess.run(["docker", "volume", "rm", self._volume(role)], capture_output=True,
                                        text=True, timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SandboxError(f"cannot remove sandbox volume: {exc}") from exc
            if result.returncode and "no such volume" not in result.stderr.lower():
                raise SandboxError(f"cannot remove sandbox volume: {result.stderr[:2048]}")
