import json
import os
import socket

import pytest

from conftest import IMAGE


async def test_new_vm_lifecycle(cloud, make_env):
    env = make_env(task={"cpus": 2, "memory_mb": 3000, "storage_mb": 10240}, destination_pool="p2")
    await env.start(False)
    (call, name, create), = cloud.calls
    assert call == "new" and name.startswith("hb-") and len(name) == 31
    assert create == {"image": IMAGE, "egress": None, "timeout": 180, "pool": "p2",
                      "cpu": 2, "memory": "3GB", "disk": "10GB"}
    audit, = env.trial_paths.trial_dir.glob(f"exe-dev-{name}-*")
    assert json.loads((audit / "creation.json").read_text())["name"] == name
    await env.stop(False)
    assert name in cloud.vms
    await env.stop(True)
    assert cloud.vms == {} and cloud.closed
    assert json.loads((audit / "deleted.json").read_text()) == {"name": name}
    await env.stop(True)  # A second stop does nothing.
    assert [c[0] for c in cloud.calls] == ["new", "rm"]


async def test_copy_of_a_paused_source_does_not_flush_it(cloud, make_env):
    from conftest import FakeVM
    cloud.add(FakeVM(cloud, "template", status="paused"))
    env = make_env(source_vm="template")
    await env.start(False)
    (call, source, name, create), = cloud.calls
    assert (call, source, create["flush"], create["egress"]) == ("cp", "template", False, None)
    assert cloud.vms["template"].status == "paused"
    await env.stop(True)
    assert list(cloud.vms) == ["template"]


async def test_running_source_is_refused(cloud, make_env):
    from conftest import FakeVM
    cloud.add(FakeVM(cloud, "template", status="running"))
    with pytest.raises(RuntimeError, match="must be paused"):
        await make_env(source_vm="template").start(False)
    assert cloud.calls == []


async def test_setup_failure_deletes_the_vm_and_keeps_the_cause(cloud, make_env):
    env = make_env(task={"workdir": "/app"})
    cloud.fail_command = "mkdir -p -- /app"
    with pytest.raises(RuntimeError, match="create the workdir.*denied by test"):
        await env.start(False)
    assert cloud.vms == {} and [c[0] for c in cloud.calls] == ["new", "rm"]
    await env.stop(True)


async def test_failed_cleanup_after_setup_failure_keeps_the_original_error(cloud, make_env):
    env = make_env(task={"workdir": "/app"})
    cloud.fail_command, cloud.fail_delete = "mkdir", True
    with pytest.raises(RuntimeError, match="create the workdir"):
        await env.start(False)
    cloud.fail_delete = False
    await env.stop(True)  # Harbor's stop tries the deletion again.
    assert cloud.vms == {}


async def test_exec_arguments(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    value = "it's \"q\" $HOME `x`\nline"
    result = await env.exec('printf %s "$V"; echo err >&2; exit 3', cwd=str(tmp_path), env={"V": value})
    assert (result.stdout, result.stderr, result.return_code) == (value, "err\n", 3)
    result = await env.exec("pwd", cwd=str(tmp_path))
    assert result.stdout == f"{tmp_path}\n"
    await env.exec("true", user="root")
    await env.exec("true", user=1000)
    assert "sudo -n -H -u root -- env" in cloud.runs[-2]
    assert "sudo -n -H -u '#1000' -- env" in cloud.runs[-1]
    result = await env.exec("id -u; exit 4", user="root")
    assert (result.stdout, result.return_code) == (f"{os.getuid()}\n", 4)
    await env.stop(True)


async def test_exec_passes_the_timeout_to_the_sdk(cloud, make_env):
    env = make_env()
    await env.start(False)
    with pytest.raises(TimeoutError):
        await env.exec("sleep 5", timeout_sec=0.2)
    await env.stop(True)


def growing(tick):
    """Whether a tick file still grows."""
    import time
    before = tick.read_text() if tick.exists() else ""
    time.sleep(0.6)
    return (tick.read_text() if tick.exists() else "") != before


LOOP = "while :; do echo >> {tick}; sleep 0.1; done"


@pytest.mark.parametrize("user", [None, "root", 1000])
async def test_timeout_stops_the_command(cloud, make_env, tmp_path, user):
    env = make_env()
    await env.start(False)
    tick = tmp_path / "tick"
    with pytest.raises(TimeoutError):
        await env.exec(LOOP.format(tick=tick), timeout_sec=0.5, user=user)
    assert tick.exists() and not growing(tick)
    await env.stop(True)


@pytest.mark.parametrize("delay", [0.5, 0])
async def test_cancellation_stops_the_command(cloud, make_env, tmp_path, delay):
    import asyncio
    env = make_env()
    await env.start(False)
    tick = tmp_path / "tick"
    task = asyncio.create_task(env.exec(LOOP.format(tick=tick)))
    await asyncio.sleep(delay)  # 0: cancelled before the command started.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not growing(tick)
    await env.stop(True)


async def test_a_failed_kill_keeps_the_original_error(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    cloud.fail_kill = True
    with pytest.raises(TimeoutError):
        await env.exec(LOOP.format(tick=tmp_path / "tick"), timeout_sec=0.3)
    await env.stop(True)


async def test_a_service_started_by_a_command_keeps_running(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    tick = tmp_path / "tick"
    result = await env.exec(f"nohup sh -c '{LOOP.format(tick=tick)}' >/dev/null 2>&1 &")
    assert result.return_code == 0 and growing(tick)
    await env.stop(True)


async def test_a_subclass_can_work_around_the_lifecycle(cloud, make_env, tmp_path):
    from harbor_exedev import ExeDevEnvironment

    class Collecting(ExeDevEnvironment):
        async def start(self, force_build):
            self.before = "ready"
            await super().start(force_build)
            self.after = (await self.exec("echo up")).stdout

        async def stop(self, delete):
            if delete:
                await self.download_file(str(tmp_path / "must-exist"), tmp_path / "kept")
            await super().stop(delete)

    env = make_env()
    env.__class__ = Collecting
    await env.start(False)
    assert (env.before, env.after) == ("ready", "up\n")
    with pytest.raises(RuntimeError, match="could not read"):
        await env.stop(True)
    assert len(cloud.vms) == 1  # It raised before super().stop(): the VM stays.
    (tmp_path / "must-exist").write_text("x")
    await env.stop(True)
    assert cloud.vms == {} and (tmp_path / "kept").read_text() == "x"


async def test_exec_streams_output_to_harbor(cloud, make_env):
    env = make_env()
    await env.start(False)
    seen = []

    async def callback(text, stream):
        seen.append((stream, text))

    with env.scoped_output_callback(callback):
        await env.exec("printf 'caf\\303'; printf '\\251\\n'")
    assert "".join(t for s, t in seen if s == "stdout") == "café\n"
    await env.stop(True)


async def test_file_round_trip(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    source = tmp_path / "in.bin"
    source.write_bytes(bytes(range(256)) * 100)
    source.chmod(0o750)
    target = tmp_path / "vm" / "deep" / "file.bin"
    await env.upload_file(source, str(target))
    assert target.read_bytes() == source.read_bytes() and target.stat().st_mode & 0o777 == 0o750
    back = tmp_path / "back" / "file.bin"
    await env.download_file(str(target), back)
    assert back.read_bytes() == source.read_bytes()
    with pytest.raises(RuntimeError, match="could not read .*No such file"):
        await env.download_file(str(tmp_path / "missing"), tmp_path / "missing.out")
    assert not (tmp_path / "missing.out").exists()
    await env.stop(True)


def tree(root):
    rows = []
    for p in sorted(root.rglob("*")):
        kind = "link" if p.is_symlink() else "file" if p.is_file() else "dir" if p.is_dir() else "other"
        rows.append((str(p.relative_to(root)), kind, p.read_bytes() if kind == "file" else None,
                     os.access(p, os.X_OK) if kind == "file" else None))
    return rows


async def test_directory_round_trip(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    src = tmp_path / "src"
    (src / "sub" / "empty").mkdir(parents=True)
    (src / "name with spaces").write_text("a")
    (src / "name\nwith newline").write_text("b")
    (src / "run.sh").write_text("#!/bin/sh\n")
    (src / "run.sh").chmod(0o755)
    os.link(src / "run.sh", src / "sub" / "hard")
    os.symlink("run.sh", src / "link")
    await env.upload_dir(src, str(tmp_path / "vm"))
    assert tree(tmp_path / "vm") == tree(src)
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(tmp_path / "vm" / "sock"))
    os.symlink("/etc/passwd", tmp_path / "vm" / "outside")
    await env.download_dir(str(tmp_path / "vm"), tmp_path / "back")
    # The socket and the link out of the tree are skipped; the rest arrives.
    assert tree(tmp_path / "back") == tree(src)
    await env.stop(True)


async def test_failed_download_does_not_stop_deletion(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    with pytest.raises(RuntimeError, match="could not pack"):
        await env.download_dir(str(tmp_path / "missing"), tmp_path / "back")
    await env.stop(True)
    assert cloud.vms == {}


def test_options_and_definition(make_env):
    with pytest.raises(ValueError):
        make_env(readiness_timeout_sec=0)
    with pytest.raises(ValueError, match="docker_image or a source_vm"):
        make_env(task={"docker_image": None})
    make_env(task={"docker_image": None}, source_vm="template")


@pytest.mark.parametrize("egress", ["integrations", "all"])
async def test_egress_is_passed_only_when_set(cloud, make_env, egress):
    env = make_env(egress=egress)
    await env.start(False)
    assert cloud.calls[0][2]["egress"] == egress
    await env.stop(True)


def test_egress_values_are_checked(make_env):
    with pytest.raises(ValueError):
        make_env(egress="none")


@pytest.mark.parametrize("network", [{"network_mode": "no-network"},
                                     {"network_mode": "allowlist", "allowed_hosts": ["example.com"]}])
def test_tasks_that_need_network_limits_are_refused(make_env, network):
    # The provider cannot enforce these: Harbor refuses them, also with egress="integrations".
    from harbor.models.task.config import NetworkPolicy
    with pytest.raises(ValueError, match="not supported by exe-dev"):
        make_env(network_policy=NetworkPolicy(**network), egress="integrations")
    make_env(network_policy=NetworkPolicy(network_mode="public"))


async def test_rate_limited_upload_names_the_file(cloud, make_env, tmp_path, monkeypatch):
    import exedev
    from conftest import FakeVM
    env = make_env()
    await env.start(False)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 1000)

    async def limited(self, path, data, *, mode=None):
        raise exedev.RateLimitError("ssh", 429, "rate limit exceeded")

    monkeypatch.setattr(FakeVM, "write_file", limited)
    with pytest.raises(RuntimeError, match="big.bin \\(1000 bytes\\).*task image or the source VM") as error:
        await env.upload_file(big, "/tmp/big.bin")
    assert isinstance(error.value.__cause__, exedev.RateLimitError)
    await env.stop(True)
