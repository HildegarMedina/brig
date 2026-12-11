"""CLI subprocess and real PTY checks against a stateful fake Docker executable.

The CLI and Docker subprocesses are unpatched. No Docker daemon is exercised.
"""

import errno
import os
import pickle
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from brig.models import Profile, ProfileVersion, Project, State
from brig.persistence.store import JsonStateStore
from tests.test_patch_lifecycle import DockerBoundary


class NetworkRecoveryCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="brig-network-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.backend = self.root / "docker-state.pickle"
        self.binary = self.root / "bin"
        self.binary.mkdir()
        version = ProfileVersion(1, {"python": "3.12.8"}, {}, {})
        projects = []
        for name in ("current", "idle", "busy"):
            source = self.root / name
            source.mkdir()
            (source / "keep.txt").write_text("project data")
            projects.append(Project(name, name, str(source), "test", version))
        self.store = JsonStateStore(self.data)
        self.store.save(State([Profile("test", [version])], projects))
        self.save_backend(DockerBoundary(projects))
        fake_docker = self.binary / "docker"
        fake_docker.write_text(
            f"#!{sys.executable}\n"
            "import os, pickle, sys\n"
            "from pathlib import Path\n"
            "path = Path(os.environ['BRIG_TEST_DOCKER_STATE'])\n"
            "backend = pickle.loads(path.read_bytes())\n"
            "result = backend(['docker', *sys.argv[1:]], capture_output=True)\n"
            "path.write_bytes(pickle.dumps(backend))\n"
            "sys.stdout.write(result.stdout or '')\n"
            "sys.stderr.write(result.stderr or '')\n"
            "raise SystemExit(result.returncode)\n"
        )
        fake_docker.chmod(0o755)
        repository = Path(__file__).resolve().parent.parent
        self.environment = {
            **os.environ,
            "PATH": str(self.binary) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join((str(repository), str(repository / "src"))),
            "BRIG_TEST_DOCKER_STATE": str(self.backend),
            "BRIG_NO_SELF_UPDATE_CHECK": "1",
            "BRIG_NO_UPDATE_CHECK": "1",
            "BRIG_LANG": "en",
            "NO_COLOR": "1",
        }

    def save_backend(self, backend):
        self.backend.write_bytes(pickle.dumps(backend))

    def load_backend(self):
        return pickle.loads(self.backend.read_bytes())

    def command(self, *args, terminal=False, answer="s"):
        command = [
            sys.executable,
            "-m",
            "brig",
            "--data-dir",
            str(self.data),
            *args,
        ]
        if not terminal:
            result = subprocess.run(
                command,
                env=self.environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            return result.returncode, result.stdout + result.stderr
        master, slave = pty.openpty()
        chunks = []
        answered = False
        try:
            with subprocess.Popen(
                command,
                env=self.environment,
                stdin=slave,
                stdout=slave,
                stderr=slave,
            ) as process:
                os.close(slave)
                slave = None
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.1)
                    if ready:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError as error:
                            if error.errno != errno.EIO:
                                raise
                            break
                        if not chunk:
                            break
                        chunks.append(chunk)
                        if not answered and b"[y/N]:" in b"".join(chunks):
                            os.write(master, (answer + "\n").encode())
                            answered = True
                if process.poll() is None:
                    process.terminate()
                code = process.wait(timeout=5)
        finally:
            os.close(master)
            if slave is not None:
                os.close(slave)
        return code, b"".join(chunks).decode(errors="replace")

    def prepare_exhaustion(self, failures=1):
        for name in ("idle", "busy"):
            code, output = self.command("up", name)
            self.assertEqual(code, 0, output)
        backend = self.load_backend()
        backend.projects["busy"].exec_ids = ["external-session"]
        backend.exhausted_starts = failures
        backend.calls.clear()
        self.save_backend(backend)

    def test_real_cli_prompt_recovers_and_enters_requested_project(self):
        self.prepare_exhaustion()
        code, output = self.command(
            "run",
            "current",
            "--no-update-check",
            terminal=True,
        )
        self.assertEqual(code, 0, output)
        self.assertIn("idle?", output)
        self.assertNotIn("busy?", output)
        self.assertIn("Their servers will stop", output)
        backend = self.load_backend()
        self.assertEqual(sum("up" in c for c in backend.calls), 2)
        downs = [c for c in backend.calls if "down" in c]
        self.assertEqual(len(downs), 1)
        self.assertIn("brig-idle", downs[0])
        self.assertFalse(any("--volumes" in c or "prune" in c for c in backend.calls))
        self.assertTrue(any(c[1] == "exec" for c in backend.calls))
        state = {p.name: p for p in self.store.load().projects}
        self.assertFalse(state["idle"].running)
        self.assertTrue(state["busy"].running)
        self.assertTrue(state["current"].running)
        self.assertEqual((self.root / "idle/keep.txt").read_text(), "project data")

    def test_real_cli_second_failure_prints_different_message_without_loop(self):
        self.prepare_exhaustion(failures=2)
        code, output = self.command("up", "current", terminal=True)
        self.assertEqual(code, 1, output)
        self.assertIn("failed again after cleanup", output)
        self.assertEqual(output.count("[y/N]:"), 1)
        backend = self.load_backend()
        self.assertEqual(sum("up" in c for c in backend.calls), 2)
        self.assertEqual(sum("down" in c for c in backend.calls), 1)

    def test_real_cli_decline_preserves_other_projects(self):
        self.prepare_exhaustion()
        code, output = self.command("up", "current", terminal=True, answer="n")
        self.assertEqual(code, 130, output)
        self.assertFalse(any("down" in c for c in self.load_backend().calls))
        self.assertTrue(
            next(p for p in self.store.load().projects if p.name == "idle").running
        )

    def test_real_cli_noninteractive_never_stops_other_projects(self):
        self.prepare_exhaustion()
        code, output = self.command("up", "current")
        self.assertEqual(code, 1, output)
        self.assertIn("Docker has no available network subnets", output)
        self.assertNotIn("[y/N]:", output)
        self.assertFalse(any("down" in c for c in self.load_backend().calls))

    def test_real_cli_no_input_never_prompts_even_with_terminal(self):
        self.prepare_exhaustion()
        code, output = self.command("up", "current", "--no-input", terminal=True)
        self.assertEqual(code, 1, output)
        self.assertNotIn("[y/N]:", output)
        self.assertFalse(any("down" in c for c in self.load_backend().calls))
