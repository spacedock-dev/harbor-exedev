"""One exe.dev VM for each Harbor environment, through the exedev SDK."""

import asyncio
import codecs
import json
import math
import secrets
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Literal

import exedev
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentResourceCapabilities
from harbor.environments.options import EnvironmentOptions
from harbor.environments.tar_transfer import extract_dir, pack_dir_to_file, tar_pack_succeeded
from pydantic import Field


class Options(EnvironmentOptions):
    source_vm: str | None = Field(default=None, description="Copy this paused VM instead of booting the task image.")
    destination_pool: str | None = Field(default=None, description="exe.dev pool for the new VM.")
    readiness_timeout_sec: float = Field(default=180, gt=0)
    egress: Literal["integrations", "all"] | None = Field(
        default=None, description="exe.dev egress policy. None: exe.dev's default for new VMs, the source's for copies.")


# Closing a request does not stop its command on exe.dev. So each command runs in its own session and
# writes its process group ID to a file; on an error the provider kills that group with a second request.
# The kill waits up to 5 s for the file, in case the error came before the command started.
_KILL = """\
i=0
while [ ! -s "$1" ] && [ $i -lt 20 ]; do sleep 0.25; i=$((i + 1)); done
if [ -s "$1" ]; then kill -KILL "-$(cat "$1")"; fi
rm -f "$1"
"""


def _stream(callback, name):
    """Give Harbor's output callback text, decoded across chunk borders."""
    if callback is None:
        return None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return lambda data: callback(decoder.decode(data), name)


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
        await self._vm.delete()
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

    def _command_line(self, command, cwd, env, user, group_file):
        if cwd := cwd or self.task_env_config.workdir:
            command = f"cd -- {shlex.quote(cwd)} || exit; {command}"
        argv = ["env", "--", *(f"{k}={v}" for k, v in (self._merge_env(env) or {}).items()), "bash", "-c", command]
        if (who := self._resolve_user(user)) is not None:
            argv = ["sudo", "-n", "-H", "-u", f"#{who}" if str(who).isdecimal() else str(who), "--", *argv]
        # The new session's leader is sh, so $$ is the group ID. The file goes away after a normal exit,
        # so nothing is killed then: a command can leave a service running on purpose.
        return (f"setsid -w sh -c 'echo $$ > \"$0\"; exec \"$@\"' {group_file} {shlex.join(argv)}; "
                f"c=$?; rm -f {group_file}; exit $c")

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        if self._vm is None:
            raise RuntimeError("the exe.dev VM is not running")
        callback = self._output_callback()
        group_file = f"/tmp/.hb-group-{secrets.token_hex(8)}"
        try:
            result = await self._vm.run(
                self._command_line(command, cwd, env, user, group_file), timeout=timeout_sec, max_output=sys.maxsize,
                on_stdout_bytes=_stream(callback, "stdout"), on_stderr_bytes=_stream(callback, "stderr"),
            )
        except BaseException:  # A timeout, a cancellation or a lost connection: the command may still run.
            try:
                await asyncio.shield(self._vm.run(["sudo", "-n", "sh", "-c", _KILL, "sh", group_file], timeout=30))
            except Exception:
                self.logger.warning(f"exe.dev: could not stop the command of {group_file}", exc_info=True)
            raise
        return ExecResult(stdout=result.stdout, stderr=result.stderr, return_code=result.exit_code)

    # Transfers run as root, as docker cp does: Harbor writes to /solution, /tests and /logs.

    async def upload_file(self, source_path, target_path):
        staged = f"/tmp/.hb-upload-{secrets.token_hex(8)}"
        source = Path(source_path)
        try:
            await self._vm.write_file(staged, source.read_bytes(), mode=source.stat().st_mode & 0o777)
        except exedev.RateLimitError as error:
            raise RuntimeError(f"exe.dev: its rate limit stopped the upload of {source} ({source.stat().st_size} bytes). "
                               "Put large files in the task image or the source VM.") from error
        target = shlex.quote(str(target_path))
        self._check(await self.exec(f'mkdir -p -- "$(dirname -- {target})" && mv -f -- {staged} {target}',
                                    cwd="/", user="root"), f"write {target_path}")

    async def upload_dir(self, source_dir, target_dir):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "dir.tar.gz"
            pack_dir_to_file(source_dir, archive, include_root=False)
            staged = f"/tmp/.hb-upload-{secrets.token_hex(8)}.tar.gz"
            await self.upload_file(archive, staged)
        target = shlex.quote(str(target_dir))
        self._check(await self.exec(f"mkdir -p -- {target} && tar -xzf {staged} -C {target}; c=$?; rm -f {staged}; exit $c",
                                    cwd="/", user="root"), f"unpack into {target_dir}")

    async def download_file(self, source_path, target_path):
        if self._vm is None:
            raise RuntimeError("the exe.dev VM is not running")
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        stderr = bytearray()
        with target.open("wb") as f:
            result = await self._vm.run(["sudo", "-n", "cat", "--", str(source_path)], capture=False,
                                        on_stdout_bytes=f.write, on_stderr_bytes=stderr.extend)
        if result.exit_code != 0:
            target.unlink()
            raise RuntimeError(f"exe.dev: could not read {source_path} (exit {result.exit_code}): {stderr.decode(errors='replace')}")

    async def download_dir(self, source_dir, target_dir):
        staged = f"/tmp/.hb-download-{secrets.token_hex(8)}.tar.gz"
        result = await self.exec(f"tar -czf {staged} -C {shlex.quote(str(source_dir))} .", cwd="/", user="root")
        if not tar_pack_succeeded(result.return_code, stdout=result.stdout, stderr=result.stderr, logger=self.logger):
            self._check(result, f"pack {source_dir}")
        try:
            with tempfile.TemporaryDirectory() as temporary:
                archive = Path(temporary) / "dir.tar.gz"
                await self.download_file(staged, archive)
                with archive.open("rb") as f:
                    for refused in extract_dir(f, target_dir):
                        self.logger.warning(f"exe.dev: skipped {refused} in {source_dir}")
        finally:
            await self.exec(f"rm -f {staged}", cwd="/", user="root")
