import shutil

import pytest

from caddy_mcp.caddyfile import adapt_caddyfile
from caddy_mcp.validation import normalize_admin_url, normalize_config_path, redact


@pytest.mark.skipif(shutil.which("caddy") is None, reason="Caddy is required for adaptation")
def test_redact_adapted_authorization_header():
    adapted = adapt_caddyfile(':8080 {\n reverse_proxy localhost:9000 {\n header_up Authorization "Bearer x"\n }\n}')
    handler = redact(adapted["config"])["apps"]["http"]["servers"]["srv0"]["routes"][0]["handle"][0]
    marker = handler["headers"]["request"]["set"]["Authorization"]
    assert marker.startswith("[REDACTED:") and "Bearer x" not in str(handler)


@pytest.mark.parametrize("header", ["AUTHORIZATION", "proxy-Authorization", "Cookie", "set-cookie", "X-API-KEY", "x-auth-token"])
def test_redact_credential_headers(header):
    first = redact({header: ["fixture-credential"]})
    assert first[header].startswith("[REDACTED:")
    assert redact(first) == first
    assert redact({header: ["changed"]}) != first


def test_normalize_admin_url_defaults_loopback():
    assert normalize_admin_url(None) == "http://127.0.0.1:2019"


def test_normalize_admin_url_rejects_non_http():
    with pytest.raises(ValueError, match="http or https"):
        normalize_admin_url("file:///tmp/caddy.sock")


def test_normalize_config_path_strips_slashes():
    assert normalize_config_path("/apps/http") == "apps/http"


def test_normalize_config_path_rejects_traversal():
    with pytest.raises(ValueError, match="must not contain"):
        normalize_config_path("../apps")


def test_config_prefix_only_stripped_as_whole_segment():
    assert normalize_config_path("config/apps") == "apps"
    assert normalize_config_path("configs/x") == "configs/x"
    assert normalize_config_path("config") == ""


def test_config_path_rejects_query_and_fragment():
    for bad in ("apps?x=1", "apps#frag"):
        with pytest.raises(ValueError):
            normalize_config_path(bad)
