"""The real exedev SDK over HTTP to a local server that loses connections. Commands run on this computer."""
import asyncio
import base64
import json
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path

import exedev
import pytest

from harbor_exedev import provider


class Server:
    """Answers POST /exec as exe.dev does. Each request takes the next item of cuts:
    before: lose it before it runs; after: lose it after so many seconds; bytes: after so much output;
    at_exit: just before the exit code;
    answer: do not run it, and answer with this status, or with a broken body (200).
    As on exe.dev, only the request's own process is killed then."""

    def __init__(self):
        self.cuts, self.bodies, self.port, self.listener = [], [], 0, None

    async def listen(self):
        self.listener = await asyncio.start_server(self.serve, "127.0.0.1", self.port)
        self.port = self.listener.sockets[0].getsockname()[1]

    async def refuse(self, seconds):
        self.listener.close()
        await asyncio.sleep(seconds)
        await self.listen()

    async def serve(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(int(h.split(b":")[1]) for h in head.split(b"\r\n") if h.lower().startswith(b"content-length"))
            body = (await reader.readexactly(length)).decode()
            self.bodies.append(body)
            cut = self.cuts.pop(0) if self.cuts else {}
            if status := cut.get("answer"):
                writer.write(b"HTTP/1.1 %d Test\r\nContent-Type: application/x-ndjson\r\nConnection: close\r\n"
                             b"Content-Length: 5\r\n\r\nwrong" % status)
                await writer.drain()
            elif not cut.get("before"):
                await self.run(shlex.split(body)[2], cut, reader, writer)
        finally:
            writer.close()

    async def run(self, command, cut, reader, writer):
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nConnection: close\r\n"
                     b"Transfer-Encoding: chunked\r\n\r\n")
        sent, lock = 0, asyncio.Lock()

        async def frame(value):
            data = json.dumps(value).encode() + b"\n"
            async with lock:
                writer.write(b"%x\r\n%s\r\n" % (len(data), data))
                await writer.drain()

        async def pump(pipe, name):
            nonlocal sent
            while data := await pipe.read(8192):
                await frame({name: base64.b64encode(data).decode()})
                sent += len(data)
                if sent >= cut.get("bytes", 1 << 60):
                    raise ConnectionError

        async def answer():
            await asyncio.gather(pump(proc.stdout, "stdout"), pump(proc.stderr, "stderr"))
            code = await proc.wait()
            if cut.get("at_exit"):
                raise ConnectionError
            await frame({"exit_code": code if code >= 0 else 128 - code})
            writer.write(b"0\r\n\r\n")
            await writer.drain()

        tasks = {asyncio.create_task(answer()), asyncio.create_task(reader.read())}  # Or the client goes.
        await asyncio.wait(tasks, timeout=cut.get("after"), return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if proc.returncode is None:
            os.kill(proc.pid, signal.SIGKILL)


@pytest.fixture
async def rig(make_env, tmp_path, monkeypatch):
    # The SDK runs commands in a login shell. Ours has no profile, which could reset PATH and so lose the fake sudo.
    shell = tmp_path / "login-shell"
    shell.write_text('#!/bin/sh\nexec bash -c "$2"\n')
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    server = Server()
    await server.listen()
    client = exedev.AsyncClient("test-token", base_url=f"http://127.0.0.1:{server.port}", max_retries=0)
    env = make_env()
    env._vm = exedev.AsyncVM(client._t, exedev._wire.VMInfo("hb-test", "running", "x", "https://x"))
    yield env, server
    await client.aclose()
    server.listener.close()


def starts(log):
    return log.read_text().count("start") if log.exists() else 0


def alive(text):
    return subprocess.run(["pgrep", "-f", text], capture_output=True, text=True).stdout.split()


def loop(text):
    """A command that runs until it is killed, and that alive(text) finds."""
    return f"while :; do : {text}; sleep 0.1; done"


async def test_cuts_do_not_change_the_result(rig, tmp_path):
    env, server = rig
    log = tmp_path / "log"
    server.cuts = [{}, {"after": 0.7}, {"after": 0.5}, {"bytes": 1}, {"at_exit": True}]
    result = await env.exec(
        f"echo start >> {log}; for i in $(seq 25); do echo out$i; echo err$i >&2; sleep 0.1; done; exit 7")
    expected = "".join(f"out{i}\n" for i in range(1, 26))
    assert (result.stdout, result.stderr) == (expected, expected.replace("out", "err"))
    assert (result.return_code, starts(log), server.cuts) == (7, 1, [])


async def test_command_finishes_while_connections_are_refused(rig, tmp_path):
    env, server = rig
    log, server.cuts = tmp_path / "log", [{}, {"after": 0.5}]
    task = asyncio.create_task(env.exec(f"echo start >> {log}; sleep 1.5; echo done; exit 3"))
    await asyncio.sleep(0.3)
    await server.refuse(3)
    result = await task
    assert (result.stdout, result.return_code, starts(log)) == ("done\n", 3, 1)


async def test_eight_commands_lose_all_connections_at_once(rig, tmp_path):
    env, server = rig
    server.cuts = [{}] * 8 + [{"after": 1}] * 8
    tasks = [asyncio.create_task(env.exec(f"echo start >> {tmp_path}/log{i}; sleep 2.5; echo done{i}; exit {i}"))
             for i in range(8)]
    await asyncio.sleep(0.8)
    await server.refuse(3)
    for i, result in enumerate(await asyncio.gather(*tasks)):
        assert (result.return_code, result.stdout, starts(tmp_path / f"log{i}")) == (i, f"done{i}\n", 1)


async def test_request_lost_before_it_ran_starts_the_command_once(rig, tmp_path):
    env, server = rig
    log, server.cuts = tmp_path / "log", [{"before": True}] * 2
    result = await env.exec(f"echo start >> {log}")
    assert (result.return_code, starts(log)) == (0, 1)


async def test_time_limit_counts_across_connections(rig, tmp_path):
    env, server = rig
    server.cuts, began = [{}, {"after": 0.5}, {"after": 0.5}], time.monotonic()
    with pytest.raises(TimeoutError):
        await env.exec(loop(tmp_path / "limit"), timeout_sec=2)
    assert 1.9 < time.monotonic() - began < 5 and not alive(f"{tmp_path}/limit")


async def test_cancellation_during_an_outage_stops_the_command(rig, tmp_path):
    env, server = rig
    server.cuts = [{}, {"after": 0.5}]
    task = asyncio.create_task(env.exec(loop(tmp_path / "cancel")))
    await asyncio.sleep(0.3)
    outage = asyncio.create_task(server.refuse(2))
    await asyncio.sleep(0.6)
    assert alive(f"{tmp_path}/cancel")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await outage
    assert not alive(f"{tmp_path}/cancel")


async def test_transfers_restart_after_a_cut(cloud, make_env, tmp_path):
    env = make_env()
    await env.start(False)
    source, cuts = tmp_path / "source", Path(os.environ["SSH_CUTS"])
    source.write_bytes(os.urandom(120_000))
    cuts.write_text("cut\n" * 2)
    await env.upload_file(source, str(tmp_path / "vm"))
    cuts.write_text("cut\n" * 2)
    await env.download_file(str(tmp_path / "vm"), tmp_path / "back")
    assert (tmp_path / "back").read_bytes() == source.read_bytes() and cuts.read_text() == ""
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "file").write_text("x")
    cuts.write_text("cut\n" * 2)
    await env.upload_dir(tmp_path / "dir", str(tmp_path / "vm-dir"))
    assert (tmp_path / "vm-dir" / "file").read_text() == "x" and cuts.read_text() == ""
    cuts.write_text("cut\n" * 99)
    with pytest.raises(RuntimeError, match="connection lost"):
        await env.upload_file(source, str(tmp_path / "vm"))
    await env.stop(True)


async def test_deletion_whose_answer_was_lost(cloud, make_env, monkeypatch):
    env = make_env()
    await env.start(False)
    name, delete = env._vm.name, type(env._vm).delete

    async def lose_the_answer(vm):
        if vm.name not in cloud.vms:
            raise exedev.NotFoundError("rm", 404, "not found")
        await delete(vm)
        raise exedev.NetworkError("rm", OSError("test: connection lost"))

    monkeypatch.setattr(type(env._vm), "delete", lose_the_answer)
    await env.stop(True)
    assert name not in cloud.vms and cloud.closed


async def test_only_the_command_itself_shows_its_text(rig, tmp_path):
    """A command that kills processes by name (pkill -f) must not hit the SDK's process that waits for this one."""
    env, _ = rig
    text = f"{tmp_path}/by-name"
    task = asyncio.create_task(env.exec(f"{loop(text)}; true"))
    await asyncio.sleep(1)
    monitor, = Path(tmp_path, "state/exedev/processes").glob("*/monitor")
    found = alive(text)
    assert found and monitor.read_text().strip() not in found
    for pid in found:
        os.kill(int(pid), signal.SIGTERM)
    assert (await asyncio.wait_for(task, 10)).return_code == 143


async def test_vm_that_is_not_there_during_a_reconnect_ends_the_command(rig, tmp_path):
    env, server = rig
    server.cuts = [{}, {"after": 0.5}, {"answer": 422}]
    with pytest.raises(exedev.APIError):
        await asyncio.wait_for(env.exec(loop(tmp_path / "gone")), 5)
    assert not alive(f"{tmp_path}/gone")


async def test_lost_answer_to_the_start(rig, tmp_path):
    """The command started, but we do not know it. It must not start again, also if it ended."""
    env, server = rig
    log, server.cuts = tmp_path / "log", [{"at_exit": True}]
    result = await env.exec(f"echo start >> {log}; echo done; exit 3")
    assert (result.stdout, result.return_code, starts(log)) == ("done\n", 3, 1)


async def test_server_error_while_the_command_runs(rig, tmp_path):
    env, server = rig
    log, server.cuts = tmp_path / "log", [{}, {"after": 0.3}, {"answer": 502}, {"answer": 200}]
    result = await env.exec(f"echo start >> {log}; sleep 1; exit 3")
    assert (result.return_code, starts(log), server.cuts) == (3, 1, [])


async def test_no_connection_ends_the_command_with_the_error(rig, tmp_path, monkeypatch):
    env, server = rig
    monkeypatch.setattr(provider, "_TRIES", 3)
    server.listener.close()
    with pytest.raises((exedev.CommandInterruptedError, exedev.NetworkError)):
        await env.exec("true")


async def test_vm_restart_ends_the_command_and_starts_no_second_one(rig, tmp_path):
    env, server = rig
    log = tmp_path / "log"
    # After a restart the record has another boot ID.
    with pytest.raises(exedev.ProcessLostError):
        await env.exec(f"echo start >> {log}; for d in {tmp_path}/state/exedev/processes/*; do echo other > $d/boot; done; "
                       f"kill -KILL $(cat {tmp_path}/state/exedev/processes/*/monitor); sleep 1", timeout_sec=20)
    assert starts(log) == 1


async def test_no_secret_is_left_on_the_vm(rig, tmp_path):
    """The SDK saves the command line, with the values of env. In base64, grep would not find them."""
    env, _ = rig
    result = await env.exec(f'ls {tmp_path}/state/exedev/processes/*', env={"V": "s3cr3t-value"})
    assert "monitor" in result.stdout and "command" not in result.stdout
