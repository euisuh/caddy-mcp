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
    ("[::1]:2019", False),
    ("localhost:2019", False),
    ("unix/:2019", False),
])
def test_admin_wildcard_address_variants(listen, flagged):
    assert bool(policy_findings({"admin": {"listen": listen}})) is flagged
