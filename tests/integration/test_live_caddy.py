import json
import os
import shutil
import socket
import subprocess
import time

import pytest

from caddy_mcp.caddyfile import adapt_caddyfile, validate_caddyfile
from caddy_mcp.client import CaddyAdminClient, CaddyAPIError

if os.environ.get("CI", "").lower() in {"1", "true"} and shutil.which("caddy") is None:
    pytest.fail("CI requires Caddy for live integration tests", pytrace=False)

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
            client.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_get_config(live_caddy):
    config = live_caddy.get_config()
    assert isinstance(config, dict)
    assert "admin" in config["config"] and config["etag"]


def test_load_config(live_caddy):
    config = live_caddy.get_config()["config"]
    config["logging"] = {"logs": {"default": {"level": "ERROR"}}}
    live_caddy.load_config(config, dry_run=False)
    assert live_caddy.get_config()["config"] == config


def test_load_config_dry_run(live_caddy, monkeypatch):
    monkeypatch.setenv("CADDY_ENABLE_LOCAL_VALIDATION", "1")
    before = live_caddy.get_config()
    config = {**before["config"], "logging": {"logs": {"default": {"level": "ERROR"}}}}
    result = live_caddy.load_config(config, dry_run=True)
    assert result["dry_run"] is True
    assert result["validation"]["valid"] is True, result
    assert result["changes"]["added"] == ["logging"]
    assert live_caddy.get_config() == before


def test_guarded_replacement_and_patch(live_caddy):
    original = live_caddy.get_config()
    config = {**original["config"], "logging": {"logs": {"default": {"level": "ERROR"}}}}
    assert live_caddy.load_config(config, dry_run=False, if_match=original["etag"]) == {"ok": True}
    with pytest.raises(CaddyAPIError, match="Config changed since read"):
        live_caddy.load_config(original["config"], dry_run=False, if_match=original["etag"])

    path = "logging/logs/default/level"
    preview = live_caddy.patch_config(path, "WARN")
    assert (preview["before"], preview["after"]) == ("ERROR", "WARN")
    live_caddy.patch_config(path, "WARN", dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(path)["config"] == "WARN"
    with pytest.raises(CaddyAPIError, match="Config changed since read"):
        live_caddy.patch_config(path, "INFO", dry_run=False, if_match=preview["etag"])


def test_proxy_health_and_route_edits(live_caddy):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = live_caddy.get_config()["config"]
    upstream = "127.0.0.1:39081"
    route = {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": upstream}]}]}
    config["apps"] = {"http": {"servers": {"demo": {"listen": [f"127.0.0.1:{port}"], "routes": [route]}}}}
    live_caddy.load_config(config, dry_run=False)
    assert live_caddy.upstream_health() == [{"address": upstream, "num_requests": 0, "fails": 0}]

    path = "apps/http/servers/demo/routes"
    new_route = {"handle": [{"handler": "static_response", "body": "ok"}]}
    preview = live_caddy.patch_config(path, new_route, method="POST")
    assert preview["after"] == [route, new_route]
    live_caddy.patch_config(path, new_route, method="POST", dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(path)["config"] == preview["after"]
    live_caddy.patch_config(f"{path}/1", None, method="DELETE", dry_run=False)
    assert live_caddy.get_config(path)["config"] == [route]


def test_invalid_caddyfile_and_isolated_environment(monkeypatch):
    assert validate_caddyfile(":8080 {\n not_a_directive\n}")["valid"] is False
    monkeypatch.setenv("CADDY_TEST_SENTINEL", "test-only")
    result = adapt_caddyfile(':8080 {\n respond "start-{$CADDY_TEST_SENTINEL}-end"\n}')
    assert result["ok"], result
    assert "start--end" in json.dumps(result["config"])
