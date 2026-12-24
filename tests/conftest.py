"""A local stand-in for the exedev SDK: commands run on this computer, not on a VM."""
import asyncio
import inspect
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import exedev
import pytest
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from harbor_exedev import ExeDevEnvironment

IMAGE = "registry.example/owner/task@sha256:" + "1" * 64


SUDO = """#!/bin/sh
# The tests run as the current user: drop sudo's options and run the command.
while :; do case "$1" in -n|-H) shift;; -u) shift 2;; --) shift; break;; *) break;; esac; done
exec "$@"
"""

SSH = """#!/bin/sh
# For rsync: run the command on this computer. Each line in $SSH_CUTS makes one call fail.
while case "$1" in -*) true;; *) false;; esac; do shift; done
if [ -s "$SSH_CUTS" ]; then sed -i 1d "$SSH_CUTS"; echo "test: connection lost" >&2; exit 255; fi
shift
exec sh -c "$*"
"""


@pytest.fixture(autouse=True)
def fake_tools(tmp_path_factory, monkeypatch):
    bin_dir = tmp_path_factory.mktemp("bin")
    for name, text in {"sudo": SUDO, "ssh": SSH}.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("SSH_CUTS", str(bin_dir / "ssh-cuts"))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


class FakeVM:
    def __init__(self, cloud, name, status="running", **create):
        self.cloud, self.name, self.status, self.create = cloud, name, status, create
        self.created_at = datetime(2026, 12, 22, tzinfo=timezone.utc)
        self.ssh_dest, self.tags, self.egress = f"{name}.exe.xyz", (), create.get("egress")

    async def run(self, argv, *, timeout=None, capture=True, max_output=None,
                  on_stdout_bytes=None, on_stderr_bytes=None):
        self.cloud.runs.append(argv)
        line = argv if isinstance(argv, str) else " ".join(argv)
        if self.cloud.fail_kill and "kill -KILL" in line:
            raise exedev.NetworkError("ssh", OSError("test: connection lost"))
        if self.cloud.fail_command and self.cloud.fail_command in line:
            return exedev.CommandResult(1, b"", b"denied by test\n")
        # Like exe.dev: a string is a shell command line, a list an argument list.
        command = ["bash", "-c", argv] if isinstance(argv, str) else argv
        proc = await asyncio.create_subprocess_exec(*command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                    start_new_session=True)
        chunks = {"stdout": bytearray(), "stderr": bytearray()}

        async def pump(reader, name, callback):
            while data := await reader.read(65536):
                if capture:
                    chunks[name] += data
                if callback and inspect.isawaitable(result := callback(data)):
                    await result

        # Like exe.dev: when the request ends early (timeout, cancellation), the command keeps running.
        async with asyncio.timeout(timeout):
            await asyncio.gather(pump(proc.stdout, "stdout", on_stdout_bytes),
                                 pump(proc.stderr, "stderr", on_stderr_bytes))
            code = await proc.wait()
        return exedev.CommandResult(code, bytes(chunks["stdout"]), bytes(chunks["stderr"]), capture)

    async def copy(self, name, **create):
        self.cloud.calls.append(("cp", self.name, name, create))
        return self.cloud.add(FakeVM(self.cloud, name, **create))

    async def delete(self):
        self.cloud.calls.append(("rm", self.name))
        if self.cloud.fail_delete:
            raise exedev.APIError("rm", 500, "test failure")
        del self.cloud.vms[self.name]


class FakeCloud:
    def __init__(self):
        self.vms, self.calls, self.runs = {}, [], []
        self.fail_command = self.fail_delete = self.fail_kill = None
        self.closed = False

    def add(self, vm):
        self.vms[vm.name] = vm
        return vm

    # The AsyncClient methods that the provider uses.
    async def new(self, *, name, **create):
        self.calls.append(("new", name, create))
        return self.add(FakeVM(self, name, **create))

    async def vm(self, name):
        if name not in self.vms:
            raise exedev.NotFoundError("ls", 404, "not found")
        return self.vms[name]

    async def aclose(self):
        self.closed = True


@pytest.fixture
def cloud(monkeypatch):
    fake = FakeCloud()
    monkeypatch.setattr(exedev, "AsyncClient", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def no_leftovers(tmp_path):
    """Commands that a test leaves running name tmp_path; stop them after the test."""
    yield
    subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])


@pytest.fixture
def make_env(tmp_path):
    def make(task=None, **options):
        (tmp_path / "env").mkdir(exist_ok=True)
        return ExeDevEnvironment(
            environment_dir=tmp_path / "env", environment_name="test", session_id="test__env",
            trial_paths=TrialPaths(tmp_path / "trial"),
            task_env_config=EnvironmentConfig(**{"docker_image": IMAGE, **(task or {})}), **options)
    return make
