"""One exe.dev VM for each Harbor environment, through the exedev SDK."""

import asyncio
import base64
import contextlib
import json
import math
import secrets
import shlex
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Literal

import exedev
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentResourceCapabilities
from harbor.environments.options import EnvironmentOptions
from pydantic import Field


class Options(EnvironmentOptions):
    source_vm: str | None = Field(default=None, description="Copy this paused VM instead of booting the task image.")
    destination_pool: str | None = Field(default=None, description="exe.dev pool for the new VM.")
    readiness_timeout_sec: float = Field(default=180, gt=0)
    egress: Literal["integrations", "all"] | None = Field(
        default=None, description="exe.dev egress policy. None: exe.dev's default for new VMs, the source's for copies.")


_TRIES, _RETRY_SEC = 120, 5  # Try for about 10 minutes while the connection is refused.
_COPY_TRIES = 12  # About a minute. A wrong key also fails like a lost connection.
_KILL_SEC = 60  # Keep trying this long to stop a command.
_PROCESSES = "${XDG_STATE_HOME:-$HOME/.local/state}/exedev/processes"  # Where the SDK keeps the records of spawn().


class ExeDevEnvironment(BaseEnvironment):
    options_model = Options
    options: Options

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._client = None
        self._vm = None
        self._audit_dir = None

    @staticmethod
    def type():
        return "exe-dev"

    @classmethod
    def resource_capabilities(cls):
        return EnvironmentResourceCapabilities(cpu_limit=True, cpu_request=True, memory_limit=True, memory_request=True)

    def _validate_definition(self):
        if self.os.value != "linux" or self._host_mounts or self._uses_compose:
            raise ValueError("exe.dev requires Linux and does not support host mounts or Docker Compose")
        if not self.options.source_vm and not self.task_env_config.docker_image:
            raise ValueError("exe.dev needs the task's docker_image or a source_vm")

    def _sizes(self):
        """Harbor's requests, with memory and disk rounded up to whole GB. Harbor accepts only whole CPUs."""
        sizes = {"pool": self.options.destination_pool}
        if self._effective_cpus is not None:
            sizes["cpu"] = int(self._effective_cpus)
        for key, mb in (("memory", self._effective_memory_mb), ("disk", self._effective_storage_mb)):
            if mb is not None:
                sizes[key] = f"{math.ceil(mb / 1024)}GB"
        return sizes

    def _record(self, label, record):
        (self._audit_dir / f"{label}.json").write_text(json.dumps(record, indent=2, sort_keys=True, default=str) + "\n")

    async def start(self, force_build: bool):
        if self._client is not None:
            raise RuntimeError("an exe.dev environment starts only once")
        self._client = exedev.AsyncClient()  # The token is in EXE_TOKEN.
        name = "hb-" + secrets.token_hex(14)
        self.trial_paths.trial_dir.mkdir(parents=True, exist_ok=True)
        self._audit_dir = Path(tempfile.mkdtemp(prefix=f"exe-dev-{name}-", dir=self.trial_paths.trial_dir))
        create = dict(egress=self.options.egress, timeout=self.options.readiness_timeout_sec, **self._sizes())
        # The SDK deletes the VM itself if it does not become ready, or if we are cancelled while it is made.
        if self.options.source_vm:
            source = await self._client.vm(self.options.source_vm)
            if source.status != "paused":
                raise RuntimeError(f"source VM {source.name} must be paused, not {source.status}")
            # flush=False: a flush would run a command on the source VM.
            self._vm = await source.copy(name, flush=False, **create)
        else:
            self._vm = await self._client.new(name=name, image=self.task_env_config.docker_image, **create)
        vm = self._vm
        self._record("creation", {k: getattr(vm, k) for k in ("name", "created_at", "status", "ssh_dest", "tags", "egress")})
        try:
            if workdir := self.task_env_config.workdir:
                self._check(await self.exec(f"mkdir -p -- {shlex.quote(workdir)}", cwd="/"), "create the workdir")
            if result := await self.ensure_dirs(self._mount_targets(writable_only=True)):
                self._check(result, "create the mount targets")
            await self._upload_environment_dir_after_start()
        except BaseException:
            try:
                await self._delete()
            except Exception:
                self.logger.exception(f"could not delete exe.dev VM {name} after setup failed")
            raise

    async def _delete(self):
        async def delete():
            with contextlib.suppress(exedev.NotFoundError):  # An earlier try deleted it, but its answer was lost.
                await self._vm.delete()

        await self._retry(delete)
        self._record("deleted", {"name": self._vm.name})
        self._vm = None

    async def stop(self, delete: bool):
        if delete and self._vm is not None:
            await self._delete()
        if self._vm is None and self._client is not None:
            await self._client.aclose()

    @staticmethod
    def _check(result, what):
        if result.return_code != 0:
            raise RuntimeError(f"exe.dev: could not {what} (exit {result.return_code}): {result.stderr[-4000:]}")

    async def _retry(self, request):
        """Send request(), which must be safe to repeat, again after a lost connection or a server error."""
        for tries_left in reversed(range(_TRIES)):
            try:
                return await request()
            except exedev.ExeError as error:
                lost = isinstance(error, (exedev.CommandInterruptedError, exedev.NetworkError, exedev.ProtocolError))
                if not tries_left or not (lost or isinstance(error, exedev.APIError) and error.status >= 500):
                    raise
                self.logger.warning(f"exe.dev: trying again after: {error}")
            await asyncio.sleep(_RETRY_SEC)

    def _command_line(self, name, command, cwd, env, user):
        if cwd := cwd or self.task_env_config.workdir:
            command = f"cd -- {shlex.quote(cwd)} || exit; {command}"
        argv = ["env", "--", *(f"{k}={v}" for k, v in (self._merge_env(env) or {}).items()), "bash", "-c", command]
        if (who := self._resolve_user(user)) is not None:
            argv = ["sudo", "-n", "-H", "-u", f"#{who}" if str(who).isdecimal() else str(who), "--", *argv]
        # The SDK saves the command line, with the values of env, in a file: remove it. In base64, a command that kills
        # processes by name does not match the SDK's process that waits for this one.
        line = base64.b64encode(shlex.join(argv).encode()).decode()
        return f'rm -f "{_PROCESSES}/{name}/command"; eval "$(echo {line} | base64 -d)"'

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        """Run the command as a process of its own on the VM, which a lost connection does not stop."""
        if self._vm is None:
            raise RuntimeError("the exe.dev VM is not running")
        name = "hb-" + secrets.token_hex(8)
        line = self._command_line(name, command, cwd, env, user)
        sent = False

        async def spawn():
            nonlocal sent
            if sent:  # The answer to the last request was lost. Did it start the command?
                with contextlib.suppress(ProcessLookupError):
                    return await self._vm.process(name)
            sent = True
            return await self._vm.spawn(line, name=name)

        try:
            async with asyncio.timeout(timeout_sec):
                process = await self._retry(spawn)
                result = await self._retry(lambda: process.wait(max_output=sys.maxsize))
        except BaseException:  # A timeout, a cancellation or an error: the command may still run.
            try:
                async with asyncio.timeout(_KILL_SEC):
                    await asyncio.shield(self._retry(lambda: self._kill(name)))
            except Exception:
                self.logger.warning(f"exe.dev: could not stop the process {name}", exc_info=True)
            raise
        return ExecResult(stdout=result.stdout, stderr=result.stderr, return_code=result.exit_code)

    async def _kill(self, name):
        """Kill the process and its group as root. The SDK does it as the VM's user, who may not kill sudo's processes."""
        with contextlib.suppress(ProcessLookupError, exedev.ProcessLostError):  # It did not start, or the VM restarted.
            process = await self._vm.process(name)
            if await process.poll() is None:
                await self._vm.run(["sudo", "-n", "sh", "-c", 'kill -KILL "-$1"', "sh", str(process.pid)], timeout=30)

    async def _rsync(self, *args, before=""):
        """rsync as root on the VM: Harbor writes to /solution, /tests and /logs."""
        ssh = "ssh -oBatchMode=yes -oHostKeyAlias=exe.dev"  # All VMs show the host key of exe.dev.
        argv = ["rsync", "-avzP", "--timeout=60", "-e", ssh, f"--rsync-path={before}sudo -n rsync", *args]
        for tries_left in reversed(range(_COPY_TRIES)):
            code, stderr = await self._run(argv)
            if code == 0:
                return
            if not tries_left or code in (23, 127):  # rsync could not read or write a file, or the VM has no rsync.
                raise RuntimeError(f"exe.dev: rsync failed for {self._vm.name} (exit {code}): {stderr}")
            self.logger.warning(f"exe.dev: trying again after: {stderr}")
            await asyncio.sleep(_RETRY_SEC)

    @staticmethod
    async def _run(argv):
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, stderr = await process.communicate()
        finally:
            if process.returncode is None:
                process.terminate()
        return process.returncode, stderr.decode(errors="replace")[-4000:]

    async def upload_file(self, source_path, target_path):
        await self._rsync(str(Path(source_path).resolve()), f"{self._vm.ssh_dest}:{target_path}",
                          before=f"sudo -n mkdir -p -- {shlex.quote(str(PurePosixPath(target_path).parent))} && ")

    async def upload_dir(self, source_dir, target_dir):
        # Send what is in the directory, not the directory: its mode and owner must not reach target_dir.
        entries = [str(path) for path in Path(source_dir).resolve().iterdir()]
        self._check(await self.exec(f"mkdir -p -- {shlex.quote(str(target_dir))}", cwd="/", user="root"), f"make {target_dir}")
        if entries:
            await self._rsync(*entries, f"{self._vm.ssh_dest}:{target_dir}/")

    async def download_file(self, source_path, target_path):
        target = Path(target_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        await self._rsync("--copy-links", f"{self._vm.ssh_dest}:{source_path}", str(target))

    async def download_dir(self, source_dir, target_dir):
        target = Path(target_dir).resolve()
        target.mkdir(parents=True, exist_ok=True)
        # Skip sockets and devices, and links that point out of the directory.
        await self._rsync("--no-D", "--safe-links", f"{self._vm.ssh_dest}:{source_dir}/", f"{target}/")
