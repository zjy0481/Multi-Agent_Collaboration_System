"""Trusted entry point copied into a disposable Docker validation container.

All input and archive inspection and command execution happen inside that container.
Path and export validation helpers are also used by the host.
"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import sys
import threading
import zipfile
import zlib


MAX_MEMBER = 1024 * 1024
MAX_EXPANDED = 16 * MAX_MEMBER
MAX_ENTRIES = 256
MAX_OUTPUT = 64 * 1024
MAX_EXPORTS = 8
MAX_EXPORT_BYTES = 4 * MAX_MEMBER


def validation_path(path):
    if not isinstance(path, str) or len(path) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise ValueError("invalid relative validation path")
    if "\\" in path or ":" in path:
        raise ValueError("validation paths must be relative POSIX paths")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.endswith((" ", ".")) or len(part.encode("utf-8")) > 255:
            raise ValueError("unsafe validation path component")
    return path


def distinct_paths(entries):
    """Check duplicates, file/directory conflicts and ambiguous casing."""
    explicit = set()
    tree = {}
    for path, directory in entries:
        parts = validation_path(path).split("/")
        key = path.casefold()
        if key in explicit:
            raise ValueError("duplicate validation path")
        explicit.add(key)
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            node = (prefix, directory or index < len(parts))
            if tree.setdefault(prefix.casefold(), node) != node:
                raise ValueError("conflicting validation paths")


def validate_exports(paths):
    if len(paths) > MAX_EXPORTS:
        raise ValueError("at most 8 exports per validation")
    distinct_paths((path, False) for path in paths)
    if any(not path.lower().endswith(".png") for path in paths):
        raise ValueError("exports must be relative PNG paths under /scratch")
    return paths


def png_structure_valid(data):
    """Check PNG framing and chunk checksums without decompressing untrusted image data."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset, image = 8, False
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(data) or zlib.crc32(data[offset + 4:end]) != int.from_bytes(data[end:end + 4], "big"):
            return False
        if offset == 8 and (kind != b"IHDR" or length != 13):
            return False
        if kind == b"IEND":
            return image and length == 0 and end + 4 == len(data)
        if kind == b"IDAT" and length:
            image = True
        offset = end + 4
    return False


def scratch_file(path):
    parts = path.split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/scratch", flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("unsafe")
            data = stream.read(MAX_MEMBER + 1)
            if len(data) > MAX_MEMBER:
                raise ValueError("too_large")
            if not png_structure_valid(data):
                raise ValueError("invalid_png")
            return data
    finally:
        os.close(directory)


def collect_exports(paths):
    # Positional payloads only. The host chooses all destination paths from its own request.
    records, remaining = [], MAX_EXPORT_BYTES
    for path in validate_exports(paths):
        try:
            data = scratch_file(path)
            if len(data) > remaining:
                raise ValueError("total_limit")
            remaining -= len(data)
            records.append({"data": base64.b64encode(data).decode("ascii")})
        except FileNotFoundError:
            records.append({"status": "missing"})
        except OSError:
            records.append({"status": "unsafe"})
        except ValueError as exc:
            records.append({"status": str(exc)})
    return records


def verify_bytes(data, expected):
    if len(data) != expected["size"] or hashlib.sha256(data).hexdigest() != expected["sha256"]:
        raise ValueError("content size or digest differs from the authorized version")


def mounted_bytes(expected):
    path = Path("/inputs") / expected["version_id"] / "artifact"
    with path.open("rb") as source:
        data = source.read(MAX_MEMBER + 1)
    if len(data) > MAX_MEMBER:
        raise ValueError("input exceeds 1 MiB")
    verify_bytes(data, expected)
    return data


def write_input(expected, data):
    path = Path(expected["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as destination:
        destination.write(data)
    path.chmod(0o555 if expected["executable"] else 0o444)


def materialize(inputs):
    distinct_paths((item["path"], False) for item in inputs)
    if sum(item["size"] for item in inputs) > MAX_EXPANDED:
        raise ValueError("validation inputs exceed the expanded size limit")
    for expected in inputs:
        write_input(expected, mounted_bytes(expected))


def materialized_inputs_unchanged(inputs):
    """Recheck input copies, without following links created by the command."""
    for item in inputs:
        parts = item["path"].split("/")
        directory = os.open("/workspace", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                expected_mode = 0o555 if item["executable"] else 0o444
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != expected_mode:
                    return False
                verify_bytes(source.read(MAX_MEMBER + 1), item)
        except (OSError, ValueError):
            return False
        finally:
            os.close(directory)
    return True


def unpack_package(package, manifest):
    expected = {item["path"]: item for item in manifest}
    distinct_paths((path, False) for path in expected)
    if sum(item["size"] for item in manifest) > MAX_EXPANDED:
        raise ValueError("manifest exceeds the expanded size limit")
    with zipfile.ZipFile(io.BytesIO(mounted_bytes(package))) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
            raise ValueError("ZIP exceeds entry or expanded size limit")
        paths = []
        files = {}
        directories = []
        for entry in entries:
            directory = entry.is_dir()
            if entry.orig_filename != entry.filename:
                raise ValueError("invalid ZIP member name")
            path = validation_path(entry.filename[:-1] if directory else entry.filename)
            paths.append((path, directory))
            mode = entry.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if (file_type not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                    or mode & 0o7000 or entry.flag_bits & 1 or entry.external_attr & 0x400):
                raise ValueError("ZIP contains encrypted, linked, privileged or special entries")
            if directory:
                if entry.file_size:
                    raise ValueError("ZIP directory contains file data")
                directories.append(path)
                continue
            if entry.file_size > MAX_MEMBER:
                raise ValueError("ZIP member exceeds 1 MiB")
            item = expected.get(path)
            if item is None or entry.file_size != item["size"]:
                raise ValueError("ZIP member differs from the authorized manifest")
            executable = bool(mode & 0o100)
            if executable != item["executable"] or (not executable and mode & 0o111):
                raise ValueError("ZIP member executable permission differs from the manifest")
            files[path] = (entry, mode)
        distinct_paths(paths)
        if files.keys() != expected.keys():
            raise ValueError("ZIP file list differs from the authorized manifest")
        for path in directories:
            Path(path).mkdir(parents=True, exist_ok=True)
        receipt = []
        for item in manifest:
            entry, mode = files[item["path"]]
            with archive.open(entry) as source:
                data = source.read(MAX_MEMBER + 1)
            verify_bytes(data, item)
            write_input(item, data)
            receipt.append({**item, "mode": f"{stat.S_IMODE(mode):04o}"})
        return receipt


def drain(stream, buffer):
    with stream:
        while chunk := stream.read(8192):
            if len(buffer) <= MAX_OUTPUT:
                buffer.extend(chunk[:MAX_OUTPUT + 1 - len(buffer)])


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_command(command, timeout, mode="test"):
    result = {"process_started": False, "exit_code": None, "timed_out": False, "stdout": "", "stderr": "",
              "stdout_truncated": False, "stderr_truncated": False}
    bash = shutil.which("bash") if mode == "test" else None
    if mode == "test" and not bash:
        return {**result, "execution_status": "startup_failed", "error": "test mode requires bash with pipefail"}
    shell = [bash, "-eo", "pipefail", "-c", command] if mode == "test" else ["/bin/sh", "-c", command]
    try:
        process = subprocess.Popen(shell, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError:
        return {**result, "execution_status": "startup_failed", "error": "could not start validation shell"}
    result["process_started"] = True
    out, err = bytearray(), bytearray()
    workers = [threading.Thread(target=drain, args=(stream, buffer), daemon=True)
               for stream, buffer in ((process.stdout, out), (process.stderr, err))]
    for worker in workers:
        worker.start()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        result["timed_out"] = True
    finally:
        # Also reclaim background processes when the shell exits normally.
        stop_group(process)
        process.wait()
    for worker in workers:
        worker.join(timeout=1)
    for name, buffer, worker in zip(("stdout", "stderr"), (out, err), workers):
        result[f"{name}_truncated"] = len(buffer) > MAX_OUTPUT or worker.is_alive()
        result[name] = bytes(buffer[:MAX_OUTPUT]).decode("utf-8", "replace")
    return {**result, "exit_code": process.returncode,
            "execution_status": "timed_out" if result["timed_out"] else "exited"}


def main():
    request = json.load(sys.stdin)
    result = {"process_started": False, "exit_code": None, "timed_out": False, "stdout": "", "stderr": "",
              "stdout_truncated": False, "stderr_truncated": False,
              "inputs_verified": False, "inputs_unchanged": None}
    package = request.get("package")
    if request["phase"] == "execute":
        # This phase runs against the prepared volume mounted read-only by Docker.
        # Reject an unavailable or altered tree before invoking the untrusted shell.
        result["inputs_verified"] = materialized_inputs_unchanged(request["inputs"])
        if result["inputs_verified"]:
            result.update(run_command(request["command"], request["command_timeout"], request.get("mode", "test")))
            result["inputs_unchanged"] = materialized_inputs_unchanged(request["inputs"])
            if request.get("exports") and result["inputs_unchanged"] and result["execution_status"] == "exited":
                result["_export_data"] = collect_exports(request["exports"])
        else:
            result["execution_status"] = "input_invalid"
            result["error"] = "prepared validation inputs could not be verified"
        print(json.dumps(result, ensure_ascii=True), flush=True)
        return
    try:
        if package is None:
            materialize(request["inputs"])
        else:
            result["package_files"] = unpack_package(package, request["inputs"])
            result["package_verified"] = True
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile, EOFError) as exc:
        result["execution_status"] = "package_invalid" if package is not None else "input_invalid"
        result["error"] = str(exc) if isinstance(exc, ValueError) else "could not read or materialize authorized inputs"
        if package is not None:
            result["package_verified"] = False
    else:
        result["inputs_verified"] = True
        result["execution_status"] = "not_requested"
        result["inputs_unchanged"] = materialized_inputs_unchanged(request["inputs"])
        if not result["inputs_unchanged"]:
            result["error"] = "prepared validation inputs could not be verified"
    print(json.dumps(result, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
