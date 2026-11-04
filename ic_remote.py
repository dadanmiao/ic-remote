"""Local OpenSSH automation for a Linux EDA project. No third-party packages."""
import argparse
import base64
from contextlib import ExitStack
import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from remote_worker import digest


class RemoteError(RuntimeError):
    pass


def default_config():
    if os.name == "nt":
        return Path.home() / "Documents/Codex/DevTools/config/ic-remote/lab.json"
    return Path.home() / ".config/ic-remote/lab.json"


def ssh_arguments(config, interactive=False):
    args = [config.get("ssh", "ssh"), "-p", str(config["port"]),
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes"]
    if interactive:
        args += ["-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1"]
    else:
        args += ["-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-i", config["key_file"]]
    if config.get("known_hosts"):
        args += ["-o", "UserKnownHostsFile=" + config["known_hosts"]]
    return args + [config["user"] + "@" + config["host"]]


class Client:
    def __init__(self, config):
        self.config = config
        self.worker = Path(__file__).with_name("remote_worker.py").read_text(encoding="utf-8")

    def _request(self, action, arguments=None, source=None, destination=None):
        payload = {"root": self.config["root"], "action": action}
        payload.update(arguments or {})
        encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode("ascii")
        command = " ".join(shlex.quote(arg) for arg in
                           [self.config.get("remote_python", "/usr/bin/python3"), "-c", self.worker, encoded])
        args = ssh_arguments(self.config) + [command]
        with ExitStack() as stack:
            stdin = stack.enter_context(open(source, "rb")) if source else subprocess.DEVNULL
            stdout = stack.enter_context(open(destination, "wb")) if destination else subprocess.PIPE
            result = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=120)
        if result.returncode:
            error = result.stderr.decode("utf-8", "replace").strip()
            if result.returncode == 255:
                error += "\nSSH authentication/connection failed. Complete authorize in a visible terminal first."
            raise RemoteError(error or "Remote operation exited " + str(result.returncode))
        return result.stdout

    def request(self, action, **arguments):
        return json.loads(self._request(action, arguments).decode("utf-8"))

    def upload(self, source, path, if_sha256=None):
        source = Path(source)
        arguments = {"path": path, "sha256": digest(source)}
        if if_sha256 is not None:
            arguments["if_sha256"] = if_sha256
        return json.loads(self._request("upload", arguments, source=source))

    def download(self, path, destination):
        info = self.request("stat", path=path)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            self._request("download", {"path": path}, destination=temporary)
            if digest(temporary) != info["sha256"]:
                raise RemoteError("Download checksum mismatch; local destination was not replaced")
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
        return {"path": path, "local": str(destination), **info}

    def wait(self, ident, seconds):
        deadline = time.monotonic() + seconds
        while True:
            state = self.request("status", id=ident)
            if state["state"] in ("succeeded", "failed") or time.monotonic() >= deadline:
                return state
            time.sleep(min(2, max(0, deadline - time.monotonic())))

    def collect(self, ident, destination):
        state = self.request("status", id=ident)
        if state["state"] not in ("succeeded", "failed"):
            raise RemoteError("Wait until the job finishes before collecting stable artifacts")
        destination = Path(destination)
        job_dir = ".ic-remote/jobs/" + ident
        downloaded = [self.download(job_dir + "/output.log", destination / "output.log")]
        (destination / "status.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        log = (destination / "output.log").read_text(encoding="utf-8", errors="replace")
        result_dirs = list(dict.fromkeys(re.findall(r"^Results directory: (.+)$", log, re.M)))
        for number, directory in enumerate(result_dirs):
            directory = directory.strip()
            for entry in self.request("list", path=directory):
                name = entry["name"]
                if entry["type"] == "file" and Path(name).suffix in (".json", ".log", ".txt"):
                    downloaded.append(self.download(directory + "/" + name,
                                                    destination / ("result-" + str(number)) / name))
        return {"job": state, "downloaded_files": len(downloaded) + 1, "local": str(destination)}

    def workflow(self, stage, source):
        source = Path(source).resolve()
        files = ["server_smoke.sh"] if stage == "smoke" else [
            "run_legacy_baseline.sh", "legacy_baseline_tb.sv", "baseline_control_stubs.sv",
            "legacy_fetch/Decompose.v", "legacy_fetch/CtoI16.v", "legacy_fetch/m_CtoI.v",
            "legacy_fetch/riscv.h", "legacy_fetch/manifest.json"]
        # Check all inputs before changing anything remotely.
        for name in files:
            if not (source / name).is_file():
                raise RemoteError("Missing workflow input: " + str(source / name))
        for name in files:
            self.upload(source / name, name)
        script = "server_smoke.sh" if stage == "smoke" else "run_legacy_baseline.sh"
        return self.request("start", command=["bash", script], cwd=".",
                            environment=self.config.get("environment", {}))


def initialize(path, host, user, root, port):
    if not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", host) or host.startswith("-"):
        raise ValueError("Invalid SSH hostname")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
        raise ValueError("Invalid SSH username")
    if not root.startswith("/") or root == "/" or not 1 <= port <= 65535:
        raise ValueError("Use an absolute Linux project directory and a valid SSH port")
    path = Path(path)
    if path.exists():
        raise ValueError("Configuration already exists; edit it explicitly instead of overwriting")
    path.parent.mkdir(parents=True, exist_ok=True)
    private = path.parent / "id_ed25519_ic_remote"
    if private.exists() or private.with_suffix(".pub").exists():
        raise ValueError("Dedicated key already exists; refusing to replace it")
    ssh = shutil.which("ssh")
    keygen = shutil.which("ssh-keygen")
    if not ssh or not keygen:
        raise ValueError("OpenSSH ssh and ssh-keygen must be installed")
    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(private),
                    "-C", "ic-remote-project"], check=True)
    if os.name == "nt":
        result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                capture_output=True, text=True, check=True)
        sid = next(csv.reader(result.stdout.strip().splitlines()))[1]
        subprocess.run(["icacls", str(private), "/inheritance:r", "/grant:r", "*" + sid + ":(F)"],
                       check=True, stdout=subprocess.DEVNULL)
    else:
        private.chmod(0o600)
    config = {"host": host, "user": user, "port": port, "root": root.rstrip("/"),
              "ssh": ssh, "key_file": str(private),
              "remote_python": "/usr/bin/python3", "environment": {}}
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"config": str(path), "public_key": str(private) + ".pub",
            "next": "Run authorize once from a visible terminal; then run doctor"}


def authorize(config):
    public = Path(config["key_file"] + ".pub").read_text(encoding="utf-8").strip()
    if not public.startswith("ssh-ed25519 ") or "\n" in public:
        raise ValueError("Expected one Ed25519 public key line")
    # Public key registration is deliberate and idempotent. Password is handled by
    # OpenSSH in the user's terminal, never by this program or a command argument.
    script = '\n'.join([
        "set -eu", "umask 077", 'mkdir -p "$HOME/.ssh"',
        'chmod 700 "$HOME/.ssh"', 'touch "$HOME/.ssh/authorized_keys"',
        "if ! grep -qxF -- " + shlex.quote(public) + ' "$HOME/.ssh/authorized_keys"; then',
        "    printf '%s\\n' " + shlex.quote(public) + ' >> "$HOME/.ssh/authorized_keys"',
        "fi", 'chmod 600 "$HOME/.ssh/authorized_keys"', "printf 'IC_REMOTE_KEY_REGISTERED\\n'"])
    print("Registering this machine's dedicated key for " + config["user"] + "@" + config["host"], flush=True)
    print("This grants persistent access as that account. Enter your password only in the SSH terminal.", flush=True)
    result = subprocess.run(ssh_arguments(config, interactive=True) + ["bash -c " + shlex.quote(script)])
    if result.returncode:
        raise RemoteError("Public key registration failed; no successful authorization was confirmed")
    return {"registration": "completed", "next": "doctor"}


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version="IC Remote 0.1.0")
    parser.add_argument("--config", type=Path, default=default_config())
    sub = parser.add_subparsers(dest="operation", required=True)
    init = sub.add_parser("init", help="Create local configuration and a dedicated key; does not contact server")
    init.add_argument("--host", required=True)
    init.add_argument("--user", required=True)
    init.add_argument("--root", required=True)
    init.add_argument("--port", type=int, default=22)
    sub.add_parser("authorize", help="Register the public key through interactive SSH, once")
    sub.add_parser("doctor")
    listing = sub.add_parser("ls")
    listing.add_argument("path", nargs="?", default=".")
    cat = sub.add_parser("cat")
    cat.add_argument("path")
    upload = sub.add_parser("upload")
    upload.add_argument("source", type=Path)
    upload.add_argument("path")
    upload.add_argument("--if-sha256")
    download = sub.add_parser("download")
    download.add_argument("path")
    download.add_argument("destination", type=Path)
    start = sub.add_parser("start", help="Start argument-list command in the remote project, without a shell")
    start.add_argument("--cwd", default=".")
    start.add_argument("command", nargs=argparse.REMAINDER)
    status = sub.add_parser("status")
    status.add_argument("id")
    status.add_argument("--wait", type=int, default=0)
    logs = sub.add_parser("logs")
    logs.add_argument("id")
    logs.add_argument("--offset", type=int)
    logs.add_argument("--tail-bytes", type=int, default=16384)
    collect = sub.add_parser("collect")
    collect.add_argument("id")
    collect.add_argument("--output", type=Path)
    workflow = sub.add_parser("workflow")
    workflow.add_argument("stage", choices=("smoke", "baseline"))
    workflow.add_argument("--source", required=True, type=Path)
    workflow.add_argument("--wait", type=int, default=0)
    args = parser.parse_args(argv)
    if args.operation == "init":
        emit(initialize(args.config, args.host, args.user, args.root, args.port))
        return 0
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if args.operation == "authorize":
        emit(authorize(config))
        return 0
    client = Client(config)
    if args.operation == "doctor":
        emit(client.request("doctor"))
    elif args.operation == "ls":
        emit(client.request("list", path=args.path))
    elif args.operation == "cat":
        print(client.request("read", path=args.path)["text"], end="")
    elif args.operation == "upload":
        emit(client.upload(args.source, args.path, args.if_sha256))
    elif args.operation == "download":
        emit(client.download(args.path, args.destination))
    elif args.operation == "start":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        emit(client.request("start", command=command, cwd=args.cwd, environment=config.get("environment", {})))
    elif args.operation == "status":
        if not 0 <= args.wait <= 30:
            parser.error("--wait must be between 0 and 30 seconds; poll again for longer jobs")
        state = client.wait(args.id, args.wait)
        emit(state)
        return 1 if state["state"] == "failed" else 0
    elif args.operation == "logs":
        emit(client.request("logs", id=args.id, offset=args.offset, tail_bytes=args.tail_bytes))
    elif args.operation == "collect":
        result = client.collect(args.id, args.output or args.config.parent / "results" / args.id)
        emit(result)
        return 1 if result["job"]["state"] == "failed" else 0
    elif args.operation == "workflow":
        if not 0 <= args.wait <= 30:
            parser.error("--wait must be between 0 and 30 seconds")
        submitted = client.workflow(args.stage, args.source)
        emit(submitted)
        if args.wait:
            state = client.wait(submitted["id"], args.wait)
            emit(state)
            if state["state"] in ("succeeded", "failed"):
                emit(client.collect(submitted["id"], args.config.parent / "results" / submitted["id"]))
            return 1 if state["state"] == "failed" else 0
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (RemoteError, OSError, ValueError, subprocess.SubprocessError) as error:
        print("ERROR: " + str(error), file=sys.stderr)
        sys.exit(1)
