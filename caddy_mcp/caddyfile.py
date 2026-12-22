from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

MAX_CONFIG_BYTES = 1024 * 1024
_caddy_slots = BoundedSemaphore(2)


def local_validation_enabled() -> bool:
    return os.environ.get("CADDY_ENABLE_LOCAL_VALIDATION", "").strip().lower() in {"1", "true", "yes"}


def _run_caddy(args: list[str], config: str, *, caddyfile: bool = True) -> subprocess.CompletedProcess[str]:
    def failed(code: int, error: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, code, "", error)

    if len(config) > MAX_CONFIG_BYTES or len(payload := config.encode("utf-8")) > MAX_CONFIG_BYTES:
        return failed(1, "Config exceeds the 1 MiB input limit")
    if not _caddy_slots.acquire(blocking=False):
        return failed(1, "Caddy validation is busy; retry later")
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ("Caddyfile" if caddyfile else "config.json")
            path.write_bytes(payload)
            binary = shutil.which("caddy")
            if binary is None:
                return failed(127, "caddy binary not found on PATH")
            command = [str(Path(binary).resolve()), *args, "--config", str(path)]
            if caddyfile:
                command += ["--adapter", "caddyfile"]
            env = dict.fromkeys(("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"), directory)
            env["PATH"] = os.defpath
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                try:
                    # POSIX ulimit caps each output file to 1 MiB before Caddy runs.
                    completed = subprocess.run(
                        ["/bin/sh", "-c", 'ulimit -f 2048 && exec "$@"', "caddy-mcp", *command],
                        cwd=directory,
                        env=env,
                        check=False,
                        stdout=stdout,
                        stderr=stderr,
                        timeout=15,
                    )
                except FileNotFoundError:
                    return failed(127, "POSIX shell not found; local validation is unavailable")
                except subprocess.TimeoutExpired:
                    return failed(124, "caddy timed out after 15s")
                if max(stdout.tell(), stderr.tell()) >= MAX_CONFIG_BYTES:
                    return failed(1, "Caddy exceeded the 1 MiB output limit")
                stdout.seek(0)
                stderr.seek(0)
                return subprocess.CompletedProcess(
                    args, completed.returncode,
                    stdout.read(MAX_CONFIG_BYTES).decode("utf-8", errors="replace"),
                    stderr.read(MAX_CONFIG_BYTES).decode("utf-8", errors="replace"),
                )
    finally:
        _caddy_slots.release()


def _validation_result(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return {
        "valid": completed.returncode == 0,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "returncode": completed.returncode,
    }


def validate_json_config(config: str) -> dict[str, Any]:
    return _validation_result(_run_caddy(["validate"], config, caddyfile=False))


def validate_caddyfile(caddyfile: str) -> dict[str, Any]:
    return _validation_result(_run_caddy(["validate"], caddyfile))


def adapt_caddyfile(caddyfile: str, dry_run: bool = False) -> dict[str, Any]:
    if dry_run:
        return {"dry_run": True, "command": ["caddy", "adapt", "--config", "<tempfile>", "--adapter", "caddyfile"], "caddyfile": caddyfile}
    completed = _run_caddy(["adapt"], caddyfile)
    if completed.returncode != 0:
        return {"ok": False, "stdout": completed.stdout, "stderr": completed.stderr, "returncode": completed.returncode}
    try:
        return {"ok": True, "config": json.loads(completed.stdout)}
    except ValueError:
        return {"ok": False, "stdout": completed.stdout, "stderr": "caddy adapt output was not JSON", "returncode": 0}
