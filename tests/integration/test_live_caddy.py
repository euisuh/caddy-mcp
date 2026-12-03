import json
import os
import shutil
import socket
import subprocess
import time

import pytest

from caddy_mcp.client import CaddyAdminClient, CaddyAPIError

pytestmark = pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy is not installed")


@pytest.fixture
def live_caddy(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config_path = tmp_path / "caddy.json"
    config_path.write_text(json.dumps({"admin": {"listen": f"127.0.0.1:{port}"}}))
    client = CaddyAdminClient(f"http://127.0.0.1:{port}", timeout=0.5)
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    with (tmp_path / "caddy.log").open("w+") as log:
        process = subprocess.Popen(
            ["caddy", "run", "--config", str(config_path)],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    client.get_config()
                    break
                except CaddyAPIError:
                    time.sleep(0.1)
            else:
                pytest.fail("Caddy admin API did not become ready within 10 seconds")
            if process.poll() is not None:
                log.seek(0)
                pytest.fail(f"Caddy exited during startup: {log.read()}")
            yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_get_config(live_caddy):
    config = live_caddy.get_config()
    assert isinstance(config, dict)
    assert "admin" in config


def test_load_config(live_caddy):
    config = live_caddy.get_config()
    config["logging"] = {"logs": {"default": {"level": "ERROR"}}}
    live_caddy.load_config(config, dry_run=False)
    assert live_caddy.get_config() == config


def test_load_config_dry_run(live_caddy):
    before = live_caddy.get_config()
    config = {**before, "logging": {"logs": {"default": {"level": "ERROR"}}}}
    result = live_caddy.load_config(config, dry_run=True)
    assert result["dry_run"] is True
    assert live_caddy.get_config() == before
