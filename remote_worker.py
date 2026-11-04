"""Project-scoped SSH operations. Compatible with remote Python 3.6+."""
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


RUNNER = r'''
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

job = Path(sys.argv[1])
spec = json.loads((job / "spec.json").read_text(encoding="utf-8"))
def save(state):
    target = job / ("finished.json" if "exit_code" in state else "running.json")
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(str(temp), str(target))
state = {"id": job.name, "state": "starting", "command": spec["command"],
         "started_utc": datetime.datetime.utcnow().isoformat() + "Z"}
try:
    env = os.environ.copy()
    env.update(spec.get("environment", {}))
    with (job / "output.log").open("ab", buffering=0) as log:
        process = subprocess.Popen(spec["command"], cwd=spec["cwd"], env=env,
                                   stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT)
        state.update(state="running", pid=process.pid)
        save(state)
        code = process.wait()
    state.update(state="succeeded" if code == 0 else "failed", exit_code=code)
except OSError as error:
    state.update(state="failed", exit_code=127, error=str(error))
state["finished_utc"] = datetime.datetime.utcnow().isoformat() + "Z"
save(state)
'''


def digest(path):
    value = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def checked_path(root, relative):
    candidate = Path(os.path.realpath(os.path.join(str(root), relative)))
    if os.path.commonpath([str(root), str(candidate)]) != str(root):
        raise ValueError("Path escapes configured project root: " + relative)
    return candidate


def json_out(value):
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))


def job_path(root, job_id):
    if not job_id or any(c not in "0123456789abcdefTZ-" for c in job_id):
        raise ValueError("Invalid job ID")
    return checked_path(root, ".ic-remote/jobs/" + job_id)


def perform(payload):
    configured = os.path.abspath(payload["root"])
    root = Path(os.path.realpath(configured))
    if root.parent == root:
        raise ValueError("Use a project directory, not a filesystem root")
    action = payload["action"]
    if action == "doctor":
        json_out({"platform": platform.platform(), "python": sys.version.split()[0],
                  "root": str(root), "configured_root": configured, "root_exists": root.is_dir(),
                  "tools": {name: shutil.which(name) for name in
                            ("bash", "vivado", "vcs", "xrun", "dc_shell", "genus",
                             "riscv64-unknown-elf-gcc")}})
    elif action == "list":
        path = checked_path(root, payload.get("path", "."))
        entries = []
        for entry in sorted(path.iterdir()):
            info = entry.lstat()
            kind = "symlink" if stat.S_ISLNK(info.st_mode) else (
                "directory" if stat.S_ISDIR(info.st_mode) else "file")
            entries.append({"name": entry.name, "type": kind, "bytes": info.st_size})
        json_out(entries)
    elif action == "stat":
        path = checked_path(root, payload["path"])
        json_out({"bytes": path.stat().st_size, "sha256": digest(path)})
    elif action == "read":
        path = checked_path(root, payload["path"])
        limit = payload.get("limit", 262144)
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("File exceeds text read limit; use download")
        json_out({"path": payload["path"], "text": data.decode("utf-8", "replace")})
    elif action == "upload":
        target = checked_path(root, payload["path"])
        if target == root:
            raise ValueError("Upload requires a file path")
        expected_previous = payload.get("if_sha256")
        if expected_previous is not None and digest(target) != expected_previous:
            raise ValueError("Remote file changed; upload was not applied")
        target.parent.mkdir(parents=True, exist_ok=True)
        previous_mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(target.parent), delete=False) as stream:
                temporary = Path(stream.name)
                shutil.copyfileobj(sys.stdin.buffer, stream)
            if digest(temporary) != payload["sha256"]:
                raise ValueError("Upload checksum mismatch; destination was not replaced")
            if previous_mode is not None:
                os.chmod(str(temporary), previous_mode)
            os.replace(str(temporary), str(target))
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink()
        json_out({"path": payload["path"], "sha256": payload["sha256"], "bytes": target.stat().st_size})
    elif action == "download":
        path = checked_path(root, payload["path"])
        with path.open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
    elif action == "start":
        command = payload["command"]
        if not command or not all(isinstance(arg, str) for arg in command):
            raise ValueError("Command must be a nonempty argument list")
        cwd = checked_path(root, payload.get("cwd", "."))
        if not cwd.is_dir():
            raise ValueError("Working directory does not exist")
        ident = datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
        job = job_path(root, ident)
        job.mkdir(parents=True, mode=0o700)
        spec = {"command": command, "cwd": str(cwd), "environment": payload.get("environment", {})}
        (job / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        (job / "runner.py").write_text(RUNNER, encoding="utf-8")
        (job / "status.json").write_text(json.dumps({"id": ident, "state": "queued"}), encoding="utf-8")
        (job / "output.log").touch()
        try:
            subprocess.Popen([sys.executable, str(job / "runner.py"), str(job)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        except OSError as error:
            (job / "status.json").write_text(json.dumps({"id": ident, "state": "failed",
                                                         "exit_code": 127, "error": str(error)}))
            raise
        json_out({"id": ident, "state": "submitted"})
    elif action == "status":
        job = job_path(root, payload["id"])
        for name in ("finished.json", "running.json", "status.json"):
            if (job / name).exists():
                json_out(json.loads((job / name).read_text(encoding="utf-8")))
                break
        else:
            raise ValueError("Job status is unavailable")
    elif action == "logs":
        path = job_path(root, payload["id"]) / "output.log"
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            offset = payload.get("offset")
            start = max(0, end - payload.get("tail_bytes", 16384)) if offset is None else offset
            stream.seek(start)
            data = stream.read(262144)
            next_offset = stream.tell()
        json_out({"text": data.decode("utf-8", "replace"), "offset": start,
                  "next_offset": next_offset, "total_bytes": end})
    else:
        raise ValueError("Unknown action: " + action)


if __name__ == "__main__":
    try:
        perform(json.loads(base64.b64decode(sys.argv[1]).decode("utf-8")))
    except (OSError, ValueError) as error:
        sys.stderr.buffer.write((json.dumps({"error": str(error)}, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.exit(1)
