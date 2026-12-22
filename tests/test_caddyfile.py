import os
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import pytest

from caddy_mcp.caddyfile import adapt_caddyfile, validate_caddyfile


def test_adapt_caddyfile_dry_run_returns_command_preview():
    result = adapt_caddyfile("example.com { respond ok }", dry_run=True)
    assert result["dry_run"] is True
    assert result["command"][:2] == ["caddy", "adapt"]


def test_adapt_preview_rejects_oversized_input():
    with pytest.raises(ValueError, match="input limit"):
        adapt_caddyfile("é" * (1024 * 1024), dry_run=True)


def test_adapt_rejects_deep_json_output():
    output = '{"x":' * 70 + 'null' + '}' * 70
    completed = CompletedProcess(["adapt"], 0, stdout=output, stderr="")
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=completed):
        with pytest.raises(ValueError, match="nesting limit"):
            adapt_caddyfile("x")

def test_validate_caddyfile_uses_caddy_binary():
    completed = type("Completed", (), {"returncode": 0, "stdout": "", "stderr": "valid"})()
    with patch("caddy_mcp.caddyfile.shutil.which", return_value="/bin/sh"), patch("caddy_mcp.caddyfile.subprocess.run", side_effect=lambda command, **kwargs: CompletedProcess(command, completed.returncode)):
        assert validate_caddyfile("example.com { respond ok }")["valid"] is True


def test_missing_caddy_binary_is_reported_not_raised():
    with patch("caddy_mcp.caddyfile.shutil.which", return_value=None):
        result = validate_caddyfile("x")
    assert result["valid"] is False and "not found" in result["stderr"]


def test_timeout_is_reported_not_raised():
    with patch("caddy_mcp.caddyfile.shutil.which", return_value="/bin/sh"), patch("caddy_mcp.caddyfile.subprocess.run", side_effect=TimeoutExpired("caddy", 15)):
        result = adapt_caddyfile("x", dry_run=False)
    assert result["ok"] is False and "timed out" in result["stderr"]


def test_adapt_failure_and_non_json_output():
    bad = type("C", (), {"returncode": 1, "stdout": "", "stderr": "syntax"})()
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=bad):
        assert adapt_caddyfile("x", dry_run=False)["ok"] is False
    junk = type("C", (), {"returncode": 0, "stdout": "not json", "stderr": ""})()
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=junk):
        assert adapt_caddyfile("x", dry_run=False)["ok"] is False


def test_subprocess_uses_private_home_and_sanitized_environment(monkeypatch):
    monkeypatch.setenv("CADDY_TEST_SENTINEL", "test-only")
    def run(command, *, env, cwd, **kwargs):
        assert "CADDY_TEST_SENTINEL" in os.environ
        assert set(env) == {"HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "PATH"}
        assert env["HOME"] == env["XDG_CONFIG_HOME"] == env["XDG_DATA_HOME"] == cwd
        assert kwargs["timeout"] == 15
        return CompletedProcess(command, 0)

    with patch("caddy_mcp.caddyfile.shutil.which", return_value="/bin/sh"), patch("caddy_mcp.caddyfile.subprocess.run", side_effect=run):
        assert validate_caddyfile("example.com { respond ok }")["valid"]


def test_large_input_is_rejected_before_caddy_runs():
    with patch("caddy_mcp.caddyfile.subprocess.run") as run:
        result = validate_caddyfile("é" * (1024 * 1024))
    assert not result["valid"] and "input limit" in result["stderr"]
    run.assert_not_called()


def test_output_at_limit_is_discarded():
    from caddy_mcp.caddyfile import MAX_CONFIG_BYTES

    def run(command, *, stdout, **kwargs):
        stdout.write(b"x" * MAX_CONFIG_BYTES)
        return CompletedProcess(command, 0)

    with patch("caddy_mcp.caddyfile.shutil.which", return_value="/bin/sh"), patch("caddy_mcp.caddyfile.subprocess.run", side_effect=run):
        result = validate_caddyfile("example.com { respond ok }")
    assert not result["valid"] and "output limit" in result["stderr"]
    assert result["stdout"] == ""


def test_busy_validator_rejects_another_subprocess():
    from caddy_mcp.caddyfile import _caddy_slots

    with _caddy_slots, _caddy_slots, patch("caddy_mcp.caddyfile.subprocess.run") as run:
        result = validate_caddyfile("example.com { respond ok }")
    assert not result["valid"] and "busy" in result["stderr"]
    run.assert_not_called()
