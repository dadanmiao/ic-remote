import ast
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ic_remote import Client, RemoteError, ssh_arguments

PROJECT = Path(__file__).resolve().parents[1]


class LocalClient(Client):
    """Exercise the real worker protocol with local processes, not an SSH server."""
    def _request(self, action, arguments=None, source=None, destination=None):
        payload = {"root": self.config["root"], "action": action}
        payload.update(arguments or {})
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        with ExitStack() as stack:
            stdin = stack.enter_context(open(source, "rb")) if source else subprocess.DEVNULL
            stdout = stack.enter_context(open(destination, "wb")) if destination else subprocess.PIPE
            result = subprocess.run([sys.executable, str(PROJECT / "remote_worker.py"), encoded],
                                    stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=15)
        if result.returncode:
            raise RemoteError(result.stderr.decode("utf-8", "replace"))
        return result.stdout


class RemoteTests(unittest.TestCase):
    def setUp(self):
        container = PROJECT / ".test-results"
        container.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="case-", dir=container)
        self.base = Path(self.temporary.name).resolve()
        self.assertTrue(self.base.is_relative_to(container.resolve()))
        self.root = self.base / "remote project"
        self.root.mkdir()
        self.client = LocalClient({"root": str(self.root)})

    def tearDown(self):
        # All recursive cleanup targets stay inside the verified test workspace.
        self.temporary.cleanup()

    def local_file(self, name, data):
        path = self.base / name
        path.write_bytes(data)
        return path

    def wait_job(self, command):
        submitted = self.client.request("start", command=command)
        state = self.client.wait(submitted["id"], 10)
        self.assertIn(state["state"], ("succeeded", "failed"))
        return state

    def test_binary_round_trip_and_literal_filename(self):
        data = bytes(range(256)) * 50
        source = self.local_file("source.bin", data)
        remote = "space dir/quote' 中文.txt"
        self.client.upload(source, remote)
        destination = self.base / "download.bin"
        self.client.download(remote, destination)
        self.assertEqual(destination.read_bytes(), data)

    def test_upload_checksum_failure_preserves_old_file(self):
        (self.root / "data.txt").write_bytes(b"old")
        source = self.local_file("source.txt", b"new")
        with self.assertRaisesRegex(RemoteError, "checksum mismatch"):
            self.client._request("upload", {"path": "data.txt", "sha256": "0" * 64}, source=source)
        self.assertEqual((self.root / "data.txt").read_bytes(), b"old")
        self.assertEqual([p.name for p in self.root.iterdir()], ["data.txt"])

    def test_conditional_upload_prevents_lost_update(self):
        source = self.local_file("source.txt", b"first")
        first = self.client.upload(source, "data.txt")
        source.write_bytes(b"second")
        self.client.upload(source, "data.txt", first["sha256"])
        with self.assertRaisesRegex(RemoteError, "Remote file changed"):
            self.client.upload(source, "data.txt", first["sha256"])
        self.assertEqual((self.root / "data.txt").read_bytes(), b"second")

    def test_traversal_and_absolute_escape_rejected(self):
        outside = self.local_file("outside.txt", b"private")
        for name in ("../outside.txt", str(outside)):
            with self.subTest(path=name):
                with self.assertRaisesRegex(RemoteError, "escapes configured project root"):
                    self.client.request("read", path=name)

    def test_symlink_escape_rejected(self):
        outside = self.local_file("outside.txt", b"private")
        try:
            (self.root / "escape").symlink_to(outside)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                self.skipTest("Windows account lacks symlink privilege")
            raise
        with self.assertRaisesRegex(RemoteError, "escapes configured project root"):
            self.client.request("read", path="escape")

    def test_large_text_requires_download(self):
        (self.root / "large.txt").write_bytes(b"x" * 262145)
        with self.assertRaisesRegex(RemoteError, "exceeds text read limit"):
            self.client.request("read", path="large.txt")

    def test_job_arguments_are_not_shell_evaluated(self):
        literal = "quotes' \" $() ; & spaces"
        state = self.wait_job([sys.executable, "-c", "import sys; print(sys.argv[1])", literal])
        self.assertEqual(state["exit_code"], 0)
        self.assertIn(literal, self.client.request("logs", id=state["id"])["text"])

    def test_failed_job_and_incremental_logs(self):
        state = self.wait_job([sys.executable, "-c", "import sys; print('failure-marker'); sys.exit(7)"])
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["exit_code"], 7)
        first = self.client.request("logs", id=state["id"], offset=0)
        second = self.client.request("logs", id=state["id"], offset=first["next_offset"])
        self.assertIn("failure-marker", first["text"])
        self.assertEqual(second["text"], "")

    def test_unavailable_executable_is_recorded_as_failure(self):
        state = self.wait_job(["ic-remote-nonexistent-program-012345"])
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["exit_code"], 127)

    def test_collect_preserves_failure_and_downloads_reports(self):
        directory = self.root / "results" / "sample"
        directory.mkdir(parents=True)
        (directory / "summary.json").write_text('{"passed": false}')
        (directory / "simv").write_bytes(b"not-an-artifact")
        command = [sys.executable, "-c",
                   "import sys; print('Results directory: ' + sys.argv[1]); sys.exit(1)", str(directory)]
        state = self.wait_job(command)
        destination = self.base / "artifacts"
        result = self.client.collect(state["id"], destination)
        self.assertEqual(result["job"]["state"], "failed")
        self.assertTrue((destination / "result-0" / "summary.json").is_file())
        self.assertFalse((destination / "result-0" / "simv").exists())

    def test_job_id_cannot_traverse(self):
        with self.assertRaisesRegex(RemoteError, "Invalid job ID"):
            self.client.request("status", id="../../outside")

    def test_workflow_missing_input_does_not_upload_anything(self):
        with self.assertRaisesRegex(RemoteError, "Missing workflow input"):
            self.client.workflow("baseline", self.base)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_ssh_host_verification_and_dedicated_identity(self):
        arguments = ssh_arguments({"host": "lab", "user": "student", "port": 22,
                                   "key_file": "key with spaces"})
        self.assertIn("StrictHostKeyChecking=yes", arguments)
        self.assertIn("IdentitiesOnly=yes", arguments)
        self.assertIn("BatchMode=yes", arguments)
        self.assertEqual(arguments[-1], "student@lab")

    def test_remote_worker_and_runner_python36_syntax(self):
        from remote_worker import RUNNER
        ast.parse((PROJECT / "remote_worker.py").read_text(encoding="utf-8"), feature_version=(3, 6))
        ast.parse(RUNNER, feature_version=(3, 6))


if __name__ == "__main__":
    unittest.main()
