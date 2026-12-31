"""Exercise upgrade and rollback against real on-disk pins, with disposable provider probes."""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from harness_api import codex_upgrade as upgrade
from harness_api.adapters import hash_file, qualification_identity
from harness_api.common import Fault
from harness_api.config import CODEX, IMAGE, Harness, Model, WebSearch, load_config
from harness_api.search.native import identity, qualification_key, report_path, supports_search


@pytest.mark.parametrize("version", ["0.178.9", "0.180.0-beta.2", "0.180.0.1", "0.180", "latest", None, 1])
def test_search_rejects_unsupported_versions(version):
    assert not supports_search(dict(transport="codex-app-server", version=version))
    assert not supports_search(dict(transport="codex-cli", version="0.180.0"))


def reports(cfg):
    h = cfg.harnesses["codex"]
    base = dict(
        profile="wsl2",
        version=h.qualified_version,
        credential_ref=h.credential_ref,
        executable_sha256=hash_file(Path(h.executable["wsl2"])),
        launcher_sha256=cfg.isolation.launcher_sha256["wsl2"],
        environment=qualification_identity(cfg),
        isolation_verified=True,
        login_permitted=True,
        live_verified=True,
        models={"text": ["high", "provider_default"]},
    )
    evidence = {
        "isolation": "passed",
        "text": [
            dict(
                requested=dict(underlying_model="text", reasoning_effort=effort),
                steering="passed",
                transport="codex-app-server",
            )
            for effort in base["models"]["text"]
        ],
    }
    return {
        CODEX: dict(
            base,
            transport="codex-app-server",
            features=["isolated_commands", "resume", "steering"],
            evidence=evidence,
        ),
        IMAGE: dict(base, transport="codex-cli", features=["image"], image_generator="image-tool"),
    }, evidence


def search_records(cfg, missing=False):
    pin = identity(cfg, reports(cfg)[0][CODEX])
    output = {}
    for kind in ("normal", "goal", "plan"):
        key = qualification_key(pin, "text", "high", kind, "live")
        output[key] = dict(
            identity=pin,
            schema_version=1,
            model="text",
            effort="high",
            mode="live",
            run_mode=kind,
            transport="codex-app-server",
            version=cfg.harnesses["codex"].qualified_version,
            effective_mode_verified=True,
            action_observed=True,
            control_passed=True,
            source_verified=True,
            scope_assessed=True,
            evidence=dict(structured_results=True, result_snippets=not missing),
        )
    report_path(cfg).write_text(json.dumps(output))


@pytest.fixture
def installation(deployment, monkeypatch, tmp_path):
    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    cfg, _, _ = deployment
    cfg.execution_profile = "wsl2"
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    cfg.runtime_root.mkdir()
    profile = private / "login"
    profile.mkdir(mode=0o700)
    (profile / "auth.json").write_text("{}")
    (profile / "auth.json").chmod(0o600)

    def executable(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(path))
        path.chmod(0o700)
        return path

    pkg = tmp_path / "share/harness-api"
    launcher = executable(pkg / "codex-cli-linux.py")
    executable(pkg / "provider-proxy.py")
    old = executable(tmp_path / "old/bin/codex")
    helper = executable(old.with_name("codex-code-mode-host"))
    new = executable(tmp_path / "new/bin/codex")
    executable(new.with_name("codex-code-mode-host"))
    (new.parent.parent / "codex-package.json").write_text(
        json.dumps(dict(version="0.180.0", entrypoint="bin/codex"))
    )
    monkeypatch.setenv("HARNESS_INSTALLED_CODEX", str(new))
    monkeypatch.setattr(upgrade, "codex_version", Mock(return_value="0.180.0"))
    cfg.harnesses["codex"] = Harness(
        enabled=True,
        text_transport="codex-app-server",
        executable={"wsl2": str(old)},
        qualified_version="0.179.0",
        credential_ref=str(profile),
        default_model="text",
        default_reasoning_effort="high",
        models={"text": Model(efforts=["high", "provider_default"])},
        image_generator="image-tool",
        image_orchestrator="text",
    )
    cfg.isolation.launcher = {"wsl2": str(launcher)}
    cfg.isolation.launcher_sha256 = {"wsl2": hash_file(launcher)}
    cfg.isolation.qualification = private / "base.json"
    cfg.web_search = WebSearch(allowed_modes={"disabled", "live"}, code_mode_host_sha256=hash_file(helper))
    cfg.isolation.qualification.write_text(json.dumps(reports(cfg)[0]))
    search_records(cfg)
    path = tmp_path / "harness.yaml"
    path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
    return path


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="WSL upgrade checks")


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "cancel",
        "decline",
        "startup",
        "image",
        "resume",
        "search",
        "tamper",
        "rollback",
        "changed",
    ],
)
def test_switch(installation, case, monkeypatch):
    path = installation
    before = path.read_bytes()
    previous = load_config(path)
    old_search = report_path(previous).read_bytes()
    notice = upgrade.version_notice(previous)
    assert "0.179.0" in notice and "0.180.0" in notice and "--upgrade-codex" in notice
    upgrade.codex_version.assert_not_called()

    async def collect(cfg, tmp, image):
        assert image == "image-tool" and tmp.is_dir()
        assert cfg.harnesses["codex"].qualified_version == "0.180.0"
        assert path.read_bytes() == before
        data, evidence = reports(cfg)
        if case == "image":
            data.pop(IMAGE)
        if case == "resume":
            data[CODEX]["features"].remove("resume")
        return data, evidence

    async def qualify(cfg, args):
        assert args.live and args.run_mode == "all" and args.effort == "high" and args.mode == "live"
        assert args.expected_date == "2024-10-07"
        assert report_path(cfg) != report_path(previous)
        search_records(cfg, missing=case == "search")

    monkeypatch.setattr(upgrade, "collect", collect)
    monkeypatch.setattr(upgrade, "qualify", qualify)
    ask = Mock(
        side_effect=[
            "yes",
            "3.13.0",
            "2024-10-07",
            "no" if case == "cancel" else "test",
            "no" if case == "decline" else "approve",
        ]
    )

    def run():
        with upgrade.switch(path, False, ask) as pending:
            assert path.read_bytes() == before
            if case == "startup":
                return
            if case == "tamper":
                pending.cfg.isolation.qualification.write_text("{}")
            if case == "changed":
                path.write_bytes(before + b"\n")
            pending.activate()

    if case not in ("success", "rollback"):
        with pytest.raises(Fault) as exc:
            run()
        if case in ("image", "resume", "search"):
            assert exc.value.code == "capability_regression" and case in str(exc.value)
        assert path.read_bytes() == before + (b"\n" if case == "changed" else b"")
        assert report_path(previous).read_bytes() == old_search
        return
    run()
    current = load_config(path)
    assert upgrade.capabilities(current) == upgrade.capabilities(previous)
    assert current.web_search.code_mode_host_sha256 != previous.web_search.code_mode_host_sha256
    assert upgrade.version_notice(current) is None
    assert report_path(previous).read_bytes() == old_search
    if case == "rollback":
        report_path(previous).write_text("{}")
        with pytest.raises(Fault, match="previous Codex"), upgrade.switch(path, True, ask):
            pytest.fail("accepted changed search evidence")
        assert load_config(path) == current
        return
    current.session_idle_timeout_seconds = 42
    path.write_text(yaml.safe_dump(current.model_dump(mode="json")))
    with upgrade.switch(path, True, ask) as pending:
        assert load_config(path) == current
        pending.activate()
    previous.session_idle_timeout_seconds = 42
    assert load_config(path) == previous


def test_discarded_upgrade_keeps_only_sanitized_failure(installation, monkeypatch):
    from harness_api.adapters.diagnostics import FAILURE_FILE, verification

    async def fail(cfg, tmp, image):
        with verification(cfg, tmp.parent, "qualification") as trace:
            trace.last_success = "App Server initialized"
            raise Fault(503, "codex_login", "private detail")

    monkeypatch.setattr(upgrade, "collect", fail)
    before = installation.read_bytes()
    ask = Mock(side_effect=["yes", "3.13.0", "2024-10-07", "test"])
    with pytest.raises(Fault, match="private detail"), upgrade.switch(installation, False, ask):
        pytest.fail("failed login")
    private = installation.parent / "private"
    data = (private / FAILURE_FILE).read_text()
    assert "private detail" not in data
    assert json.loads(data)["error"] == "codex_login"
    assert not list(private.glob("codex-release-*"))
    assert before == installation.read_bytes()


@pytest.mark.parametrize("version", ["0.180.0-rc.1", "0.178.0"])
def test_invalid_search_candidate_stops_before_live_checks(installation, monkeypatch, version):
    upgrade.codex_version.return_value = version
    collect = Mock()
    monkeypatch.setattr(upgrade, "collect", collect)
    with (
        pytest.raises(Fault, match="stable Codex"),
        upgrade.switch(installation, False, Mock(return_value="yes")),
    ):
        pytest.fail("accepted unsupported release")
    collect.assert_not_called()


def test_upgrade_respects_disabled_search_and_absent_image(installation, monkeypatch):
    cfg = load_config(installation)
    cfg.web_search = WebSearch(mode="disabled", allowed_modes={"disabled"})
    cfg.harnesses["codex"].image_generator = None
    cfg.isolation.qualification.write_text(json.dumps({CODEX: reports(cfg)[0][CODEX]}))
    installation.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
    upgrade.installed_binary().with_name("codex-code-mode-host").unlink()

    async def collect(cfg, tmp, image):
        assert not image
        data, evidence = reports(cfg)
        return {CODEX: data[CODEX]}, evidence

    monkeypatch.setattr(upgrade, "collect", collect)
    monkeypatch.setattr(upgrade, "qualify", Mock(side_effect=AssertionError("unexpected search")))
    with upgrade.switch(installation, False, Mock(side_effect=["yes", "test", "approve"])) as pending:
        pending.activate()
    candidate = load_config(installation)
    assert candidate.web_search == cfg.web_search
    assert not report_path(candidate).exists()
    assert upgrade.capabilities(candidate) == upgrade.capabilities(cfg)


def test_installed_binary_disappears_without_disabling_pinned_version(installation):
    old = load_config(installation)
    upgrade.installed_binary().unlink()
    assert upgrade.version_notice(old) is None
    with pytest.raises(Fault, match="native WSL"), upgrade.switch(installation, False, Mock()):
        pytest.fail("candidate missing")
    assert upgrade.capabilities(old)["search"]
