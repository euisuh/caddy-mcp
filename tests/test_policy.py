import json
import sys

import pytest

from caddy_mcp.policy import main, policy_findings


@pytest.mark.parametrize("strict", [False, True])
def test_policy_reports_file_level_findings(tmp_path, monkeypatch, capsys, strict):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "caddy config.json"
    proxy = {"handler": "reverse_proxy", "transport": {
        "protocol": "http", "tls": {"insecure_skip_verify": True},
    }}
    config.write_text(json.dumps({
        "admin": {"listen": "tcp6/[::]:2019"},
        "apps": {"http": {"servers": {"demo": {"routes": [{"handle": [proxy, proxy]}]}}}},
    }))
    monkeypatch.setattr(sys, "argv", ["caddy-policy-scan", config.name, *(["--fail-on-findings"] if strict else [])])
    if strict:
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
    else:
        main()
    report = json.loads(capsys.readouterr().out)
    assert report["version"] == "2.1.0"
    results = report["runs"][0]["results"]
    assert [result["ruleId"] for result in results] == ["CADDY001", "CADDY002"]
    assert all(result["locations"] == [
        {"physicalLocation": {"artifactLocation": {"uri": "caddy%20config.json"}}}
    ] for result in results)


def test_policy_clean_and_invalid_config(tmp_path, monkeypatch, capsys):
    config = tmp_path / "caddy.json"
    config.write_text('{"admin":{"disabled":true,"listen":":2019"}}')
    monkeypatch.setattr(sys, "argv", ["caddy-policy-scan", str(config), "--fail-on-findings"])
    main()
    assert json.loads(capsys.readouterr().out)["runs"][0]["results"] == []
    config.write_text("[]")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == "" and "must be a JSON object" in output.err


@pytest.mark.parametrize(("listen", "flagged"), [
    ("tcp6/[0:0:0:0:0:0:0:0]:2019", True),
    ("[::0]:2019", True),
    ("0.0.0.0:2019", True),
    ("0.0.0.0", True),
    ("tcp6/[::]", True),
    ("::", True),
    ("tcp/", True),
    ("[::1]:2019", False),
    ("localhost:2019", False),
    ("localhost", False),
    ("unix/:2019", False),
])
def test_admin_wildcard_address_variants(listen, flagged):
    assert bool(policy_findings({"admin": {"listen": listen}})) is flagged


@pytest.mark.parametrize(("admin", "flagged"), [
    ({"listen": "192.0.2.2:2019"}, True),
    ({"listen": "127.0.0.2:2019"}, False),
    ({"listen": "localhost:2019", "remote": {"listen": ":2021"}}, False),
    ({"disabled": True, "listen": "192.0.2.2:2019"}, False),
])
def test_plaintext_admin_listener(admin, flagged):
    assert ("CADDY005" in [item["rule_id"] for item in policy_findings({"admin": admin})]) is flagged


@pytest.mark.parametrize(("proxies", "flagged"), [
    (["0.0.0.0/0"], True),
    ({"source": "static", "ranges": ["::/0"]}, True),
    (["192.0.2.0/24"], False),
])
def test_reverse_proxy_trusted_proxies(proxies, flagged):
    config = {"apps": {"route": {"handler": "reverse_proxy", "trusted_proxies": proxies}}}
    assert ("CADDY004" in {item["rule_id"] for item in policy_findings(config)}) is flagged


@pytest.mark.parametrize(("caddyfile", "expected"), [
    (
        "example.com {\n tls internal\n reverse_proxy 1.1.1.1:80\n file_server\n}",
        ["CADDY006", "CADDY007", "CADDY008", "CADDY009"],
    ),
    (
        "example.com {\n header Strict-Transport-Security max-age=3600\n"
        " reverse_proxy https://1.1.1.1\n file_server {\n hide .*\n }\n}",
        [],
    ),
    (
        "localhost {\n tls internal\n header Strict-Transport-Security max-age=3600\n"
        " reverse_proxy 192.168.1.1:80\n}",
        [],
    ),
    (
        ":8080 {\n header {\n Access-Control-Allow-Origin *\n"
        " +Access-Control-Allow-Credentials true\n }\n respond ok\n}",
        ["CADDY010"],
    ),
    (
        ":8080 {\n header Access-Control-Allow-Origin https://example.test\n"
        " header Access-Control-Allow-Credentials true\n respond ok\n}",
        [],
    ),
])
def test_caddyfile_input_emits_sarif_for_source(caddyfile, expected):
    import shutil
    import subprocess

    if shutil.which("caddy") is None:
        pytest.skip("Caddy is required for Caddyfile adaptation")
    result = subprocess.run(
        [sys.executable, "-m", "caddy_mcp.policy", "--caddyfile-stdin", "--fail-on-findings", "conf/Caddy file"],
        input=caddyfile, text=True, capture_output=True, check=False,
    )
    assert result.returncode == bool(expected), result.stderr
    findings = json.loads(result.stdout)["runs"][0]["results"]
    assert [finding["ruleId"] for finding in findings] == expected
    for finding in findings:
        assert finding["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "conf/Caddy%20file"


def test_caddyfile_scan_rejects_unmatched_import():
    import shutil
    import subprocess

    if shutil.which("caddy") is None:
        pytest.skip("Caddy is required for Caddyfile adaptation")
    result = subprocess.run(
        [sys.executable, "-m", "caddy_mcp.policy", "--caddyfile-stdin", "Caddyfile"],
        input="import missing/*.caddy\n:8080 {\n respond ok\n}\n",
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert result.stdout == "" and "import glob matched no files" in result.stderr


@pytest.mark.parametrize(("directives", "locations"), [
    ("tls internal\n file_server browse", {"CADDY006": 2, "CADDY003": 3}),
    ("tls internal # local issuer\n file_server {\n  browse\n }", {"CADDY006": 2, "CADDY003": 4}),
    ("file_server browse\n}\nother.example.net {\n file_server browse", {}),
])
def test_caddyfile_sarif_reports_unambiguous_directive_lines(directives, locations):
    import shutil
    import subprocess

    if shutil.which("caddy") is None:
        pytest.skip("Caddy is required for Caddyfile adaptation")
    result = subprocess.run(
        [sys.executable, "-m", "caddy_mcp.policy", "--caddyfile-stdin", "Caddyfile"],
        input=f"example.com {{\n {directives}\n}}\n", text=True, capture_output=True, check=True,
    )
    findings = json.loads(result.stdout)["runs"][0]["results"]
    assert "CADDY003" in {finding["ruleId"] for finding in findings}
    assert {
        finding["ruleId"]: region["startLine"]
        for finding in findings
        if (region := finding["locations"][0]["physicalLocation"].get("region"))
    } == locations


@pytest.mark.parametrize("port", [[], "443", True, 0, 65536])
def test_malformed_https_port_does_not_infer_https(port):
    config = {"apps": {"http": {"https_port": port, "servers": {"srv": {"listen": [f":{port}"]}}}}}
    assert policy_findings(config) == []
    config["apps"]["http"]["servers"]["srv"]["tls_connection_policies"] = [{}]
    assert [finding["rule_id"] for finding in policy_findings(config)] == ["CADDY007"]


def _routes(*routes):
    return {"apps": {"http": {"servers": {"s": {"routes": list(routes)}}}}}


def _ids(config):
    return [f["rule_id"] for f in policy_findings(config) if f["rule_id"] == "CADDY011"]


def test_caddy011_dead_routes():
    proxy = {"handler": "reverse_proxy", "upstreams": [{"dial": "a:80"}]}
    host = [{"host": ["a.test"]}]
    assert _ids(_routes({"handle": [proxy]}, {"match": host, "handle": [proxy]})) == ["CADDY011"]
    assert _ids(_routes({"match": host, "terminal": True, "handle": []}, {"match": host, "handle": [proxy]})) == ["CADDY011"]
    assert _ids(_routes({"match": host, "group": "g", "handle": []}, {"match": host, "group": "g", "handle": []})) == ["CADDY011"]
    sub = {"handler": "subroute", "routes": [{"handle": [proxy]}, {"handle": [proxy]}]}
    assert _ids(_routes({"handle": [sub]})) == ["CADDY011"]
    # reachable: different matchers, non-stopping earlier route, pass_thru file_server
    assert _ids(_routes({"match": host, "handle": [proxy]}, {"match": [{"host": ["b.test"]}], "handle": [proxy]})) == []
    assert _ids(_routes({"handle": [{"handler": "headers"}]}, {"handle": [proxy]})) == []
    assert _ids(_routes({"handle": [{"handler": "file_server", "pass_thru": True}]}, {"handle": [proxy]})) == []
