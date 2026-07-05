from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
COLLECT_PATH = ROOT / "collect.py"


def load_collect_module():
    spec = importlib.util.spec_from_file_location("olav_collector_collect", COLLECT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.pop("olav_collector_collect", None)
    spec.loader.exec_module(module)
    return module


def test_load_credentials_env_overrides_file(tmp_path, monkeypatch):
    mod = load_collect_module()
    env_file = tmp_path / "credentials.env"
    env_file.write_text(
        "DEFAULT_USERNAME=file_user\n"
        "DEFAULT_PASSWORD=file_pass\n"
        "DEFAULT_SECRET=file_secret\n"
        "DEFAULT_PORT=2222\n"
    )
    monkeypatch.setenv("DEFAULT_USERNAME", "env_user")
    monkeypatch.setenv("DEFAULT_PORT", "2022")

    creds = mod.load_credentials(env_file)

    assert creds["DEFAULT_USERNAME"] == "env_user"
    assert creds["DEFAULT_PASSWORD"] == "file_pass"
    assert creds["DEFAULT_SECRET"] == "file_secret"
    assert creds["DEFAULT_PORT"] == "2022"


def test_load_hosts_parses_defaults_and_skips_comments(tmp_path):
    mod = load_collect_module()
    hosts_csv = tmp_path / "hosts.csv"
    hosts_csv.write_text(
        "hostname,ip,platform,role,site,environment,port,username,password,secret\n"
        "R1,192.0.2.1,cisco_ios,core,lab,prod,,,,\n"
        "#ignored,192.0.2.2,cisco_ios,,,,,,,\n"
    )

    hosts = mod.load_hosts(
        hosts_csv,
        {"DEFAULT_USERNAME": "u", "DEFAULT_PASSWORD": "p", "DEFAULT_SECRET": "s", "DEFAULT_PORT": "2222"},
    )

    assert len(hosts) == 1
    host = hosts[0]
    assert host["hostname"] == "R1"
    assert host["ip"] == "192.0.2.1"
    assert host["port"] == 2222
    assert host["username"] == "u"
    assert host["password"] == "p"
    assert host["secret"] == "s"


def test_load_hosts_rejects_missing_columns(tmp_path):
    mod = load_collect_module()
    hosts_csv = tmp_path / "hosts.csv"
    hosts_csv.write_text("hostname,ip\nR1,192.0.2.1\n")

    with pytest.raises(ValueError):
        mod.load_hosts(hosts_csv, {})


def test_blacklist_and_load_commands(tmp_path):
    mod = load_collect_module()
    cmd_dir = tmp_path / "commands"
    cmd_dir.mkdir()
    (cmd_dir / "cisco_ios.csv").write_text(
        "command\n"
        "show version\n"
        "show ip route\n"
        "\n"
    )
    (tmp_path / "blacklist.csv").write_text(
        "platform,command,reason\n"
        "cisco_ios,show ip route,blocked\n"
        "*,show secret,blocked everywhere\n"
    )

    rules = mod.load_blacklist(tmp_path / "blacklist.csv")
    assert mod.is_blacklisted("show ip route", "cisco_ios", rules) == (True, "show ip route")
    assert mod.is_blacklisted("show secret stats", "juniper_junos", rules) == (True, "show secret")
    assert mod.is_blacklisted("show version", "cisco_ios", rules) == (False, "")
    assert mod.load_commands(cmd_dir, "cisco_ios", rules) == ["show version"]


def test_load_commands_missing_file_returns_empty(tmp_path):
    mod = load_collect_module()
    assert mod.load_commands(tmp_path, "cisco_ios", []) == []


def test_safe_name_is_unique():
    mod = load_collect_module()
    used: set[str] = set()
    first = mod._safe_name("show version", used)
    second = mod._safe_name("show version", used)

    assert first == "show_version"
    assert second == "show_version__2"


def test_collect_device_writes_meta_and_outputs(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.setitem(sys.modules, "netmiko", ModuleType("netmiko"))

    calls: list[str] = []

    class FakeConn:
        def enable(self):
            calls.append("enable")

        def send_command(self, cmd, read_timeout=None):
            calls.append(cmd)
            return f"output:{cmd}"

        def disconnect(self):
            calls.append("disconnect")

    monkeypatch.setattr(mod, "_connect_with_retry", lambda *args, **kwargs: FakeConn())

    host = {
        "hostname": "R1",
        "ip": "192.0.2.1",
        "platform": "cisco_ios",
        "role": "core",
        "site": "lab",
        "environment": "test",
        "port": 22,
        "username": "u",
        "password": "p",
        "secret": "enable",
    }

    summary = mod.collect_device(
        host,
        ["show version", "show version"],
        tmp_path,
        "2026-05-28T10:00:00Z",
    )

    assert summary["ok"] == 2
    assert summary["failed"] == 0
    assert calls[0] == "enable"
    assert calls[-1] == "disconnect"
    device_dir = tmp_path / "devices" / "R1"
    assert (device_dir / "_meta.yaml").exists()
    assert (device_dir / "show_version.txt").read_text().startswith("# command: show version")
    assert (device_dir / "show_version__2.txt").exists()


def test_collect_device_keeps_pipe_commands(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.setitem(sys.modules, "netmiko", ModuleType("netmiko"))

    seen = {}

    class FakeConn:
        def send_command(self, cmd, read_timeout=None):
            seen["cmd"] = cmd
            return "filtered"

        def disconnect(self):
            pass

    monkeypatch.setattr(mod, "_connect_with_retry", lambda *args, **kwargs: FakeConn())

    host = {
        "hostname": "R1",
        "ip": "192.0.2.1",
        "platform": "cisco_ios",
        "role": "",
        "site": "",
        "environment": "",
        "port": 22,
        "username": "u",
        "password": "p",
    }

    mod.collect_device(host, ["show running-config | include hostname"], tmp_path, "2026-05-28T10:00:00Z")

    assert seen["cmd"] == "show running-config | include hostname"


def test_collect_device_connect_failure(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.setitem(sys.modules, "netmiko", ModuleType("netmiko"))
    monkeypatch.setattr(mod, "_connect_with_retry", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))

    summary = mod.collect_device(
        {
            "hostname": "R1",
            "ip": "192.0.2.1",
            "platform": "cisco_ios",
            "role": "",
            "site": "",
            "environment": "",
            "port": 22,
            "username": "u",
            "password": "p",
        },
        ["show version", "show ip route"],
        tmp_path,
        "2026-05-28T10:00:00Z",
    )

    assert summary["ok"] == 0
    assert summary["failed"] == 2
    assert summary["errors"] and summary["errors"][0].startswith("connect:")


def test_collect_device_command_failure_counts_failed(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.setitem(sys.modules, "netmiko", ModuleType("netmiko"))

    class FakeConn:
        def __init__(self):
            self.disconnected = False

        def send_command(self, cmd, read_timeout=None):
            if cmd == "bad command":
                raise RuntimeError("boom")
            return "ok"

        def disconnect(self):
            self.disconnected = True

    conn = FakeConn()
    monkeypatch.setattr(mod, "_connect_with_retry", lambda *args, **kwargs: conn)

    summary = mod.collect_device(
        {
            "hostname": "R1",
            "ip": "192.0.2.1",
            "platform": "cisco_ios",
            "role": "",
            "site": "",
            "environment": "",
            "port": 22,
            "username": "u",
            "password": "p",
        },
        ["good command", "bad command"],
        tmp_path,
        "2026-05-28T10:00:00Z",
    )

    assert summary["ok"] == 1
    assert summary["failed"] == 1
    assert any(entry.startswith("bad command:") for entry in summary["errors"])
    assert conn.disconnected is True


def test_main_defaults_output_dir_with_hhmmss(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.chdir(tmp_path)

    tasks_dir = tmp_path / "tasks" / "demo"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "hosts.csv").write_text(
        "hostname,ip,platform\n"
        "R1,192.0.2.1,cisco_ios\n"
    )
    (tasks_dir / "cisco_ios.csv").write_text("command\nshow version\n")
    (tmp_path / "blacklist.csv").write_text("platform,command,reason\n")

    fixed_now = datetime(2026, 5, 28, 10, 11, 12, tzinfo=timezone.utc)

    class FakeDatetime:
        @staticmethod
        def now(tz=None):
            return fixed_now

    monkeypatch.setattr(mod, "datetime", FakeDatetime)
    monkeypatch.setattr(mod.atexit, "register", lambda func: None)

    seen = {}

    def fake_collect_device(host, commands, output_dir, collected_at, timeout=30, retries=2):
        seen["output_dir"] = output_dir
        seen["commands"] = list(commands)
        seen["collected_at"] = collected_at
        return {"hostname": host["hostname"], "ok": 1, "failed": 0, "errors": []}

    monkeypatch.setattr(mod, "collect_device", fake_collect_device)
    monkeypatch.setattr(mod, "write_manifest", lambda *args, **kwargs: {"bundle_id": "x"})

    rc = mod.main(["--task", "demo"])

    assert rc == 0
    assert seen["commands"] == ["show version"]
    assert seen["output_dir"] == Path("output") / "demo" / "2026-05-28" / "101112"
    assert seen["collected_at"] == "2026-05-28T10:11:12Z"


def test_main_appends_suffix_on_output_dir_collision(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.chdir(tmp_path)

    tasks_dir = tmp_path / "tasks" / "demo"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "hosts.csv").write_text("hostname,ip,platform\nR1,192.0.2.1,cisco_ios\n")
    (tasks_dir / "cisco_ios.csv").write_text("command\nshow version\n")
    (tmp_path / "blacklist.csv").write_text("platform,command,reason\n")

    fixed_now = datetime(2026, 5, 28, 10, 11, 12, tzinfo=timezone.utc)

    class FakeDatetime:
        @staticmethod
        def now(tz=None):
            return fixed_now

    monkeypatch.setattr(mod, "datetime", FakeDatetime)
    monkeypatch.setattr(mod.atexit, "register", lambda func: None)

    first = tmp_path / "output" / "demo" / "2026-05-28" / "101112"
    first.mkdir(parents=True)

    seen = {}

    def fake_collect_device(host, commands, output_dir, collected_at, timeout=30, retries=2):
        seen["output_dir"] = output_dir
        return {"hostname": host["hostname"], "ok": 1, "failed": 0, "errors": []}

    monkeypatch.setattr(mod, "collect_device", fake_collect_device)
    monkeypatch.setattr(mod, "write_manifest", lambda *args, **kwargs: {"bundle_id": "x"})

    rc = mod.main(["--task", "demo"])

    assert rc == 0
    assert seen["output_dir"] == Path("output") / "demo" / "2026-05-28" / "101112_2"


def test_list_tasks_detects_profiles_and_skips_references(tmp_path, monkeypatch):
    mod = load_collect_module()
    monkeypatch.chdir(tmp_path)

    (tmp_path / "tasks" / "alpha").mkdir(parents=True)
    (tmp_path / "tasks" / "alpha" / "hosts.csv").write_text("hostname,ip,platform\n")
    (tmp_path / "tasks" / "references").mkdir(parents=True)
    (tmp_path / "tasks" / "references" / "hosts.csv").write_text("hostname,ip,platform\n")

    assert mod.list_tasks(tmp_path / "tasks") == ["alpha"]
