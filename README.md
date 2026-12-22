# harbor-exedev

A Harbor (0.28 to 0.31) environment provider that runs each trial in its own [exe.dev](https://exe.dev) VM. It uses the official [`exedev`](https://exe.dev/deploy/python-sdk) SDK.

Install it into the same environment as Harbor, and give it an exe.dev API token in `EXE_TOKEN`. The token needs the commands `new,cp,ls,ssh,rm`. Make it with `--tag`, so that it can see and delete only the VMs that it creates:

```sh
ssh exe.dev ssh-key generate-api-key --label=harbor --tag=harbor --exp=30d '--cmds="new,cp,ls,ssh,rm"'
export EXE_TOKEN=exe1.…
```

Trial environment configuration:

```json
{
  "import_path": "harbor_exedev:ExeDevEnvironment",
  "kwargs": {}
}
```

- Without `source_vm`, the provider boots the task's `docker_image`. With `kwargs.source_vm`, it copies that VM, which must be paused. It does not run a command on the source.
- `kwargs.destination_pool` selects an exe.dev pool. `kwargs.readiness_timeout_sec` (default 180) limits the wait for the new VM.
- Harbor's CPU, memory and disk requests go to exe.dev. Memory and disk are rounded up to whole GB.
- `kwargs.egress` is `"integrations"` (no internet) or `"all"`. Without it, a new VM gets exe.dev's default (`all`) and a copy keeps its source's policy. Linux only. No Docker Compose and no host mounts. Tasks that need `no-network` or an allowlist are refused, because the provider cannot enforce them.
- Uploads go through the exe.dev API in 63 KiB parts, and the API's rate limit stops large files (a 100 MiB file failed). Put large files in the task image or the source VM.
- If setup fails after the VM is created, the provider deletes the VM and raises the original error. `stop(delete=True)` deletes the VM. The provider deletes only the VM that it created.
- Commands run in Bash, as the task's user through `sudo` when Harbor gives one. Closing a request does not stop its command on exe.dev. So each command runs in its own session, and when `exec` fails (timeout, cancellation, lost connection) the provider kills that session's process group with one more request, as root, and then raises the original error. After a normal exit nothing is killed, so a command can leave a service running in the background.
- Limits: a process that starts its own session (for example with `setsid`) escapes that kill. If the Harbor process is killed hard, the command runs on until the VM is deleted.
- File and directory transfers run as root, as `docker cp` does. Directories go as one tar archive. A download skips sockets, devices and links that point out of the directory.
- The trial directory gets `exe-dev-<vm>-*/creation.json` and `deleted.json`.

Tests use a local stand-in for the SDK:

```sh
python -m pytest
```

## License

MIT. Copyright (c) 2026 Spacedock Project.
