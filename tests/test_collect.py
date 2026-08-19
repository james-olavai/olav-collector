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
    commands, dropped = mod.load_commands(cmd_dir, "cisco_ios", rules)
    assert commands == ["show version"]
    assert dropped == {"blacklist": 1}


def test_load_commands_missing_file_returns_empty(tmp_path):
    mod = load_collect_module()
    assert mod.load_commands(tmp_path, "cisco_ios", []) == ([], {})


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


# ── broad sweep: exclusions, classes, and the comment-stripping they need ─────

def _exclusions_file(tmp_path):
    (tmp_path / "exclusions.csv").write_text(
        "platform,command,class,reason\n"
        "# a comment whose text contains commas: config mode, reload, erase\n"
        "cisco_ios,ping,interactive,bare ping opens a dialog\n"
        "cisco_ios,show running-config,sensitive,config body in plaintext\n"
    )
    return tmp_path / "exclusions.csv"


def test_comment_lines_are_ignored_not_parsed(tmp_path):
    """A `#` line contains commas, so DictReader would turn it into a rule.

    Without stripping, the comment above yields command=" reload" — a rule that
    silently drops a real command on whatever platform its first field matched.
    """
    mod = load_collect_module()
    rules = mod.load_exclusions(_exclusions_file(tmp_path))
    assert [r[1] for r in rules] == ["ping", "show running-config"]
    assert all("reload" not in r[1] for r in rules)


def test_interactive_commands_are_dropped_from_the_sweep(tmp_path):
    """`ping` with no argument opens a dialog and burns timeout x retries."""
    mod = load_collect_module()
    cmd_dir = tmp_path / "commands"
    cmd_dir.mkdir()
    (cmd_dir / "cisco_ios.csv").write_text(
        "command\nshow version\nping\nping 8.8.8.8\nshow running-config\n")
    rules = mod.load_exclusions(_exclusions_file(tmp_path))

    commands, dropped = mod.load_commands(
        cmd_dir, "cisco_ios", [], rules, frozenset({"interactive"}))
    # Prefix match takes `ping 8.8.8.8` with it — same semantics as the
    # blacklist, and a targeted ping belongs in a hand-written task.
    assert commands == ["show version", "show running-config"]
    assert dropped == {"interactive": 2}


def test_config_bodies_ship_by_default_and_leave_with_no_config(tmp_path):
    """The sensitive class is opt-out, not opt-in: config-bearing analysis is
    most of what a bundle is for. `--no-config` is the affirmative act."""
    mod = load_collect_module()
    cmd_dir = tmp_path / "commands"
    cmd_dir.mkdir()
    (cmd_dir / "cisco_ios.csv").write_text("command\nshow version\nshow running-config\n")
    rules = mod.load_exclusions(_exclusions_file(tmp_path))

    kept, _ = mod.load_commands(cmd_dir, "cisco_ios", [], rules, frozenset({"interactive"}))
    assert "show running-config" in kept

    dropped_cfg, counts = mod.load_commands(
        cmd_dir, "cisco_ios", [], rules, frozenset({"interactive", "sensitive"}))
    assert dropped_cfg == ["show version"]
    assert counts == {"sensitive": 1}


def test_exclusions_do_not_apply_to_another_platform(tmp_path):
    mod = load_collect_module()
    cmd_dir = tmp_path / "commands"
    cmd_dir.mkdir()
    (cmd_dir / "arista_eos.csv").write_text("command\nping\n")
    rules = mod.load_exclusions(_exclusions_file(tmp_path))
    commands, _ = mod.load_commands(
        cmd_dir, "arista_eos", [], rules, frozenset({"interactive"}))
    assert commands == ["ping"], "a cisco_ios rule must not bind arista_eos"


def test_shipped_exclusions_cover_every_bare_ping_in_the_library():
    """The real files, not a fixture: every `ping`/`traceroute` row in
    tasks/references/ must be excluded, or the sweep hangs on that platform.

    This is the check that makes the default safe. It reads the shipped library,
    so a platform CSV added later with a bare `ping` fails here rather than on a
    device at 2am.
    """
    mod = load_collect_module()
    rules = mod.load_exclusions(ROOT / "exclusions.csv")
    unguarded = []
    for csv_path in sorted((ROOT / "tasks" / "references").glob("*.csv")):
        platform = csv_path.stem
        for row in mod._rows(csv_path):
            cmd = (row.get("command") or "").strip()
            if cmd.lower() in {"ping", "traceroute"} and not mod.excluded_class(
                    cmd, platform, rules):
                unguarded.append(f"{platform}: {cmd}")
    assert not unguarded, (
        f"bare interactive commands with no exclusion rule: {unguarded}"
    )


def test_the_sweep_default_points_at_the_library(tmp_path, monkeypatch):
    """With no --task and no --commands-dir, the command source is the library.

    Previously it was `tasks/`, which holds only subdirectories — so the no-task
    path could never find a single command file.
    """
    mod = load_collect_module()
    assert mod.REFERENCES_DIR == Path("tasks") / "references"
    assert (ROOT / mod.REFERENCES_DIR / "cisco_ios.csv").is_file()


def _sweep_workspace(tmp_path):
    """A miniature collector tree: library + blacklist + exclusions."""
    refs = tmp_path / "tasks" / "references"
    refs.mkdir(parents=True, exist_ok=True)   # the warning test builds it twice
    (refs / "cisco_ios.csv").write_text(
        "command\nshow version\nping\nshow running-config\n")
    (tmp_path / "hosts.csv").write_text("hostname,ip,platform\nR1,192.0.2.1,cisco_ios\n")
    (tmp_path / "blacklist.csv").write_text("platform,command,reason\n")
    (tmp_path / "exclusions.csv").write_text(
        "platform,command,class,reason\n"
        "cisco_ios,ping,interactive,dialog\n"
        "cisco_ios,show running-config,sensitive,secrets\n"
    )
    return tmp_path


def _run_sweep(mod, monkeypatch, tmp_path, argv):
    """Drive main() to the point where the per-host command plan is built."""
    monkeypatch.chdir(_sweep_workspace(tmp_path))
    monkeypatch.setattr(mod.atexit, "register", lambda func: None)
    seen = {}

    def fake_collect_device(host, commands, output_dir, collected_at, timeout=30, retries=2):
        seen["commands"] = list(commands)
        return {"hostname": host["hostname"], "ok": 1, "failed": 0, "errors": []}

    monkeypatch.setattr(mod, "collect_device", fake_collect_device)
    monkeypatch.setattr(mod, "write_manifest", lambda *a, **k: {"bundle_id": "x"})
    rc = mod.main(argv)
    assert rc == 0
    return seen


def test_main_with_no_task_sweeps_the_library_and_drops_interactive(tmp_path, monkeypatch):
    """Entry-point wiring, not just the filter function.

    A unit test that calls `load_commands` with an explicit drop set passes even
    if `main()` stops passing one — which is how a mutation removing the
    `interactive` class from the default went undetected.
    """
    mod = load_collect_module()
    seen = _run_sweep(mod, monkeypatch, tmp_path, ["-i", "hosts.csv"])
    assert "ping" not in seen["commands"], "a bare ping reached a device"
    assert seen["commands"] == ["show version", "show running-config"]


def test_main_no_config_drops_the_sensitive_class(tmp_path, monkeypatch):
    mod = load_collect_module()
    seen = _run_sweep(mod, monkeypatch, tmp_path, ["-i", "hosts.csv", "--no-config"])
    assert seen["commands"] == ["show version"]


def test_main_warns_once_before_collecting_config_bodies(tmp_path, monkeypatch, caplog):
    """The warning is the control. If it stops firing, the risk becomes silent."""
    mod = load_collect_module()
    with caplog.at_level("WARNING"):
        _run_sweep(mod, monkeypatch, tmp_path, ["-i", "hosts.csv"])
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("PLAINTEXT" in m for m in warnings), warnings

    caplog.clear()
    with caplog.at_level("WARNING"):
        _run_sweep(mod, monkeypatch, tmp_path, ["-i", "hosts.csv", "--no-config"])
    assert not [r for r in caplog.records if "PLAINTEXT" in r.message], (
        "--no-config collects no config body; warning about one is noise"
    )


# ── finding the hosts when there is no task ──────────────────────────────────

def test_the_shipped_inventory_template_parses_after_a_plain_copy():
    """`cp tasks/hosts.csv.example tasks/hosts.csv` must just work.

    The template leads with comment lines explaining the columns, and a raw
    DictReader would take the first of them as the header — so the file the error
    message tells you to copy produced "hosts.csv missing columns" on the first
    real attempt.
    """
    mod = load_collect_module()
    template = ROOT / mod.INVENTORY_TEMPLATE
    assert template.is_file(), (
        f"{mod.INVENTORY_TEMPLATE} is missing — the error path tells the reader to "
        "copy a file that does not exist"
    )
    hosts = mod.load_hosts(template, {})
    assert hosts, "the template parses to zero hosts"
    assert {h["hostname"] for h in hosts} == {"core-01", "edge-01"}
    assert {h["platform"] for h in hosts} == {"cisco_ios", "juniper_junos"}
    for h in hosts:
        assert h["port"] == 22, "blank port must fall back, not crash"


def test_a_commented_out_device_row_is_skipped_not_collected():
    """Distinct from stripping comments: `# core-02,...` means "not this one"."""
    mod = load_collect_module()
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
        f.write("# a note about this estate\n"
                "hostname,ip,platform\n"
                "core-01,10.0.0.1,cisco_ios\n"
                "# core-02,10.0.0.2,cisco_ios\n")
        path = Path(f.name)
    try:
        hosts = mod.load_hosts(path, {})
        assert [h["hostname"] for h in hosts] == ["core-01"]
    finally:
        path.unlink()


def test_a_missing_inventory_says_how_to_make_one(tmp_path, monkeypatch, caplog):
    """"Not found" is not actionable when there is no task directory to look in.

    With no --task there is nowhere for a reader to go: the default path holds no
    file in a fresh clone, and nothing told them --inventory exists or what the
    columns are.
    """
    mod = load_collect_module()
    monkeypatch.chdir(tmp_path)          # no tasks/, no hosts.csv
    with caplog.at_level("ERROR"):
        rc = mod.main([])
    assert rc == 1
    # getMessage(), not `message % args`: some records carry no args and "%"
    # formatting a bare string raises.
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "hosts.csv.example" in text, "the remedy does not name the template"
    assert "--inventory" in text, "the alternative is not mentioned"
    assert "hostname,ip,platform" in text, "the required columns are not stated"


# ── the two axes: which devices, and how many commands ───────────────────────

def _two_axis_workspace(tmp_path):
    """A tasks/ tree with two tasks, each with its own narrow command list."""
    refs = tmp_path / "tasks" / "references"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "cisco_ios.csv").write_text(
        "command\nshow version\nping\nshow running-config\nshow cdp neighbors\n")
    for task in ("site-a", "site-b"):
        d = tmp_path / "tasks" / task
        d.mkdir(parents=True, exist_ok=True)
        (d / "hosts.csv").write_text(
            f"hostname,ip,platform\n{task}-r1,10.0.0.1,cisco_ios\n")
        (d / "cisco_ios.csv").write_text("command\nshow version\n")
    (tmp_path / "blacklist.csv").write_text("platform,command,reason\n")
    (tmp_path / "exclusions.csv").write_text(
        "platform,command,class,reason\n"
        "cisco_ios,ping,interactive,dialog\n"
        "cisco_ios,show running-config,sensitive,secrets\n")
    return tmp_path


def _plan(mod, monkeypatch, tmp_path, argv, ws=None):
    # `ws` lets a test edit the workspace first: building it inside here rewrote
    # the very file one test had just changed, and the assertion then failed for a
    # reason that had nothing to do with the code.
    monkeypatch.chdir(ws if ws is not None else _two_axis_workspace(tmp_path))
    monkeypatch.setattr(mod.atexit, "register", lambda f: None)
    seen = {}

    def fake_collect_device(host, commands, output_dir, collected_at, timeout=30, retries=2):
        seen.setdefault("hosts", []).append(host["hostname"])
        seen["commands"] = list(commands)
        return {"hostname": host["hostname"], "ok": 1, "failed": 0, "errors": []}

    monkeypatch.setattr(mod, "collect_device", fake_collect_device)
    monkeypatch.setattr(mod, "write_manifest", lambda *a, **k: {"bundle_id": "x"})
    assert mod.main(argv) == 0
    return seen


def test_task_selects_the_devices_and_its_own_command_list(tmp_path, monkeypatch):
    mod = load_collect_module()
    seen = _plan(mod, monkeypatch, tmp_path, ["--task", "site-a"])
    assert seen["hosts"] == ["site-a-r1"]
    assert seen["commands"] == ["show version"]


def test_all_commands_keeps_the_task_devices_and_widens_the_commands(tmp_path,
                                                                    monkeypatch):
    """The sentence someone with several tasks was trying to say.

    Before this, "collect everything" was welded to "no --task", so sweeping one
    task's devices meant spelling out `--inventory tasks/site-a/hosts.csv` — if you
    worked out that was possible at all.
    """
    mod = load_collect_module()
    seen = _plan(mod, monkeypatch, tmp_path, ["--task", "site-b", "--all-commands"])
    assert seen["hosts"] == ["site-b-r1"], "the task must still choose the devices"
    # Library, minus the interactive class — `sensitive` stays without --no-config.
    assert seen["commands"] == ["show version", "show running-config",
                               "show cdp neighbors"]


def test_all_is_accepted_as_a_short_form(tmp_path, monkeypatch):
    mod = load_collect_module()
    seen = _plan(mod, monkeypatch, tmp_path, ["--task", "site-a", "--all"])
    assert len(seen["commands"]) == 3


def test_a_task_list_is_taken_literally_exclusions_do_not_apply(tmp_path, monkeypatch):
    """A task file is a human's instruction. Its `ping 8.8.8.8` is not the
    library's bare `ping`, and prefix matching would have taken it anyway."""
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "site-a" / "cisco_ios.csv").write_text(
        "command\nshow version\nping 8.8.8.8\n")
    seen = _plan(mod, monkeypatch, tmp_path, ["--task", "site-a"], ws=ws)
    assert "ping 8.8.8.8" in seen["commands"], (
        "an explicit targeted ping in a task file was dropped by the sweep's rules"
    )


def test_the_missing_command_file_error_offers_all_commands(tmp_path, monkeypatch,
                                                           caplog):
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "site-a" / "cisco_ios.csv").unlink()
    monkeypatch.chdir(ws)
    with caplog.at_level("ERROR"):
        rc = mod.main(["--task", "site-a"])
    assert rc == 1
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "--all-commands" in text, (
        "a task missing one platform's list should be told the way out"
    )


# ── adding your own commands ──────────────────────────────────────────────────

def test_user_commands_are_appended_to_the_library_sweep(tmp_path, monkeypatch):
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "hosts.csv").write_text(
        "hostname,ip,platform\nR1,10.0.0.1,cisco_ios\n")
    (ws / "user_commands.csv").write_text(
        "platform,command,note\n"
        "# a comment with, commas in it\n"
        "cisco_ios,show my custom thing,because this estate needs it\n")
    seen = _plan(mod, monkeypatch, tmp_path, [], ws=ws)
    assert "show my custom thing" in seen["commands"]
    # …and it is not subject to the sweep's exclusions, only the blacklist.
    assert "ping" not in seen["commands"]


def test_a_platform_the_library_never_seeded_works_from_the_overlay(tmp_path,
                                                                   monkeypatch):
    """The case the overlay exists for: no `<platform>.csv` anywhere.

    Without counting the overlay in the coverage check, `collect.py` refused the
    run with "Missing command file(s)" and the user had nowhere to put the commands
    but a shipped, tracked file.
    """
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "hosts.csv").write_text(
        "hostname,ip,platform\nSW1,10.0.0.9,ruijie_os\n")
    (ws / "user_commands.csv").write_text(
        "platform,command\nruijie_os,show version\nruijie_os,show interface status\n")
    seen = _plan(mod, monkeypatch, tmp_path, [], ws=ws)
    assert seen["commands"] == ["show version", "show interface status"]


def test_a_row_the_library_already_has_is_not_collected_twice(tmp_path, monkeypatch):
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "hosts.csv").write_text(
        "hostname,ip,platform\nR1,10.0.0.1,cisco_ios\n")
    (ws / "user_commands.csv").write_text(
        "platform,command\ncisco_ios,show version\n")
    seen = _plan(mod, monkeypatch, tmp_path, [], ws=ws)
    assert seen["commands"].count("show version") == 1


def test_the_added_count_is_what_was_added_not_the_file_length(tmp_path, monkeypatch,
                                                              caplog):
    """One new row, one duplicate. Counting the file would claim two.

    The first version did exactly that — it counted overlay rows present in the
    final plan, so a row the *library* supplied was credited to the overlay.
    """
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "tasks" / "hosts.csv").write_text(
        "hostname,ip,platform\nR1,10.0.0.1,cisco_ios\n")
    (ws / "user_commands.csv").write_text(
        "platform,command\ncisco_ios,show version\ncisco_ios,show something new\n")
    with caplog.at_level("INFO"):
        _plan(mod, monkeypatch, tmp_path, [], ws=ws)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Added 1 command(s)" in text, text
    assert "1 already in the library" in text, text


def test_the_overlay_does_not_reach_a_task_you_wrote(tmp_path, monkeypatch):
    """Same rule as exclusions: a task file is taken literally."""
    mod = load_collect_module()
    ws = _two_axis_workspace(tmp_path)
    (ws / "user_commands.csv").write_text(
        "platform,command\ncisco_ios,show my custom thing\n")
    seen = _plan(mod, monkeypatch, tmp_path, ["--task", "site-a"], ws=ws)
    assert seen["commands"] == ["show version"]


def test_the_shipped_overlay_template_parses():
    mod = load_collect_module()
    template = ROOT / "user_commands.csv.example"
    assert template.is_file()
    rows = mod.load_user_commands(template)
    assert rows, "the template parses to nothing"
    # It must demonstrate a real addition, not a row the library already has.
    for platform, cmds in rows.items():
        lib = ROOT / "tasks" / "references" / f"{platform}.csv"
        if not lib.is_file():
            continue
        existing = {r["command"].strip() for r in mod._rows(lib) if r.get("command")}
        assert not (set(cmds) & existing), (
            f"the example adds {set(cmds) & existing}, which the library already "
            "lists — it demonstrates a no-op"
        )
