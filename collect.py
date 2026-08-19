#!/usr/bin/env python3
"""OLAV offline collector — SSH network device collection to portable bundle.

Standalone script: zero OLAV dependency.  Requires only:
    pip install netmiko pyyaml

Reads:
  --inventory     CSV of devices (hostname,ip,platform,role,site,environment,port,username,password,secret)
  --commands-dir  active directory of per-platform CSVs (blacklist.csv lives at project root)
  --credentials   .env file for DEFAULT_USERNAME / DEFAULT_PASSWORD / DEFAULT_SECRET / DEFAULT_PORT
                  (environment variables of the same names take precedence)

Produces a §3-compliant bundle in --output-dir:
  <output-dir>/
  ├── manifest.yaml
  └── devices/
      └── <hostname>/
          ├── _meta.yaml
          └── <safe_cmd>.txt   (# command: ... header + raw output)

Usage:
  python collect.py --task tvt
  python collect.py --task post_task --timeout 900
  python collect.py --list-tasks
"""
from __future__ import annotations

import argparse
import atexit
import csv
import hashlib
import logging
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import yaml

UTC = timezone.utc

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("collector")

# ── Module-level constants ───────────────────────────────────────────────────

# Order matters: longer prefixes must come first so startswith() prefers
# the more specific match (e.g. "huaweicloud" before "huawei" if added later).
_VENDOR_PREFIXES = sorted([
    ("cisco",    "cisco"),    ("arista",   "arista"),  ("juniper",  "juniper"),
    ("huawei",   "huawei"),   ("paloalto", "paloalto"),("fortinet", "fortinet"),
    ("aruba",    "aruba"),    ("nokia",    "nokia"),   ("brocade",  "brocade"),
    ("extreme",  "extreme"),  ("checkpoint","checkpoint"),
    ("ubiquiti", "ubiquiti"), ("mikrotik", "mikrotik"),("vyatta",   "vyatta"),
    ("alcatel",  "alcatel"),  ("linux",    "linux"),
    ("dell",     "dell"),     ("zte",      "zte"),     ("hp",       "hp"),
], key=lambda x: -len(x[0]))

_PLATFORM_TO_NETMIKO = {
    "cisco_ios":        "cisco_ios",
    "cisco_nxos":       "cisco_nxos",
    "cisco_xr":         "cisco_xr",
    "cisco_asa":        "cisco_asa",
    "cisco_xe":         "cisco_xe",
    "arista_eos":       "arista_eos",
    "juniper_junos":    "juniper_junos",
    "huawei_vrp":       "huawei_vrp",
    "paloalto_panos":   "paloalto_panos",
    "fortinet_fortios": "fortinet",
    "linux":            "linux",
}

COLLECTOR_NAME    = "olav-collector"
COLLECTOR_VERSION = "0.2.0"


# ── CSV loaders ──────────────────────────────────────────────────────────────

def load_credentials(env_path: Path | None) -> dict[str, str]:
    """Load defaults from .env file; environment variables override file values."""
    creds: dict[str, str] = {}
    if env_path and env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            creds[k.strip()] = v.strip()
    # Environment wins
    for key in ("DEFAULT_USERNAME", "DEFAULT_PASSWORD", "DEFAULT_SECRET", "DEFAULT_PORT"):
        if os.environ.get(key):
            creds[key] = os.environ[key]
    return creds


def load_hosts(csv_path: Path, creds: dict[str, str]) -> list[dict]:
    """Parse hosts.csv into a list of host dicts with resolved credentials.

    Comment lines are stripped before parsing. This is the file a human edits most,
    and a comment placed above the header would otherwise *become* the header —
    which is how the shipped `hosts.csv.example` broke the first time it was copied.
    A row whose `hostname` is commented out is skipped separately, and both are
    wanted.
    """
    required = {"hostname", "ip", "platform"}
    hosts = []
    for row in _rows(csv_path):
        missing = required - set(row.keys())
        if missing:
            raise ValueError(f"hosts.csv missing columns: {missing}")
        hostname = row["hostname"].strip()
        if not hostname or hostname.startswith("#"):
            continue
        hosts.append({
            "hostname":    hostname,
            "ip":          row.get("ip", "").strip() or hostname,
            "platform":    row.get("platform", "").strip().lower(),
            "role":        row.get("role", "").strip(),
            "site":        row.get("site", "").strip(),
            "environment": row.get("environment", "").strip(),
            "port":        int(row.get("port", "") or creds.get("DEFAULT_PORT", "22")),
            "username":    (row.get("username", "") or "").strip() or creds.get("DEFAULT_USERNAME", ""),
            "password":    (row.get("password", "") or "").strip() or creds.get("DEFAULT_PASSWORD", ""),
            "secret":      (row.get("secret",   "") or "").strip() or creds.get("DEFAULT_SECRET", ""),
        })
    return hosts


#: The command library the broad sweep reads. Seeded once from the ntc-templates
#: index (69 platforms), but the collector never parses anything and has no
#: ntc-templates dependency — this is just a list of commands, and adding a row is
#: how you collect something OLAV cannot parse yet.
REFERENCES_DIR = Path("tasks") / "references"

#: Where the default sweep looks for its device list, and the template to copy.
#: A fresh clone has the template and not the file, so the error path below has
#: something concrete to tell the reader to run.
DEFAULT_INVENTORY = Path("tasks") / "hosts.csv"
INVENTORY_TEMPLATE = Path("tasks") / "hosts.csv.example"

#: Your own commands, added to the library sweep. A separate file because
#: `tasks/references/` is shipped and tracked: editing it means `git pull` can
#: conflict with your estate's additions, and a platform with no seeded file has
#: nowhere to put them at all. This one is gitignored and merged on top.
USER_COMMANDS = Path("user_commands.csv")


def _rows(path: Path):
    """DictReader over a CSV, minus `#` comment lines.

    These files are edited by hand on a jump host, so they carry their own
    documentation. Without this, a comment is not ignored — it is *parsed*: the
    line "…config mode, reload, erase…" splits on its commas and yields a rule
    with command=" reload".
    """
    with path.open(newline="") as f:
        yield from csv.DictReader(
            line for line in f if not line.lstrip().startswith("#")
        )


def load_blacklist(bl_path: Path) -> list[tuple[str, str]]:
    """Return list of (platform_filter, command_prefix_lowercase) tuples."""
    rules: list[tuple[str, str]] = []
    if not bl_path.exists():
        return rules
    for row in _rows(bl_path):
        platform = (row.get("platform") or "").strip()
        cmd = (row.get("command") or "").strip().lower()
        if cmd:
            rules.append((platform, cmd))
    return rules


def load_exclusions(path: Path) -> list[tuple[str, str, str]]:
    """(platform, command_prefix_lowercase, class) for the broad sweep.

    Separate from the blacklist on purpose. The blacklist is about commands that
    must never run — it applies to every task, including one a human wrote. This
    list is about the *library* in tasks/references/, which was seeded from the
    ntc-templates index: that index describes what can be parsed, and says nothing
    about what is safe to run unattended or what carries credentials.
    """
    rules: list[tuple[str, str, str]] = []
    if not path.exists():
        return rules
    for row in _rows(path):
        cmd = (row.get("command") or "").strip().lower()
        if cmd:
            rules.append(((row.get("platform") or "").strip(), cmd,
                          (row.get("class") or "").strip().lower()))
    return rules


def load_user_commands(path: Path) -> dict[str, list[str]]:
    """platform -> [command], from `user_commands.csv`.

    Order is preserved and duplicates of a library row are dropped, so adding a
    command that turns out to be in the library already is a no-op rather than a
    device answering it twice.
    """
    out: dict[str, list[str]] = {}
    if not path.exists():
        return out
    for row in _rows(path):
        platform = (row.get("platform") or "").strip().lower()
        cmd = (row.get("command") or "").strip()
        if platform and cmd:
            out.setdefault(platform, []).append(cmd)
    return out


def excluded_class(cmd: str, platform: str,
                   rules: list[tuple[str, str, str]]) -> str:
    """The class excluding *cmd*, or "" — same prefix match as the blacklist."""
    cl = cmd.strip().lower()
    for plat, rule_cmd, cls in rules:
        if plat not in ("", "*", platform):
            continue
        if cl == rule_cmd or cl.startswith(rule_cmd + " "):
            return cls
    return ""


def is_blacklisted(cmd: str, platform: str, rules: list[tuple[str, str]]) -> tuple[bool, str]:
    """Prefix-match: a rule `clear ip route` blocks `clear ip route 1.1.1.1`.

    A rule blocks the command when:
      - platform filter is "" or "*" or matches the host platform, AND
      - cmd_lower starts with rule_cmd followed by end-of-string or whitespace.
    """
    cl = cmd.strip().lower()
    for plat, rule_cmd in rules:
        if plat not in ("", "*", platform):
            continue
        if cl == rule_cmd or cl.startswith(rule_cmd + " "):
            return True, rule_cmd
    return False, ""


def load_commands(commands_dir: Path, platform: str,
                  blacklist: list[tuple[str, str]],
                  exclusions: list[tuple[str, str, str]] | None = None,
                  drop_classes: frozenset[str] = frozenset(),
                  user_commands: list[str] | None = None) -> tuple[list[str], dict[str, int]]:
    """Commands for a platform, minus the blacklist and any dropped classes.

    Returns (commands, stats) where stats counts, by reason, what did not make it
    in — plus ``"user commands added"`` for what did. Reported rather than logged
    away: a sweep that silently skips 20 commands looks identical to a library that
    never had them, and a count taken from the overlay *file* would credit it for
    rows the library already supplied.
    """
    csv_path = commands_dir / f"{platform}.csv"
    rows = list(_rows(csv_path)) if csv_path.exists() else []
    # Your own rows are appended, not merged into the file — and they are your
    # explicit instruction, so the sweep's exclusions do not apply to them (the
    # blacklist still does: never-run is never-run).
    extra = [{"command": c, "_user": True} for c in (user_commands or [])]
    if not rows and not extra:
        return [], {}

    commands: list[str] = []
    dropped: dict[str, int] = {}
    for row in rows + extra:
        cmd = (row.get("command") or "").strip()
        if not cmd:
            continue
        blocked, rule = is_blacklisted(cmd, platform, blacklist)
        if blocked:
            log.debug("blacklist: %r blocked by rule %r", cmd, rule)
            dropped["blacklist"] = dropped.get("blacklist", 0) + 1
            continue
        if cmd in commands:
            # A row you added that the library already lists is a no-op, not a
            # second collection of the same command.
            if row.get("_user"):
                dropped["already in the library"] = dropped.get(
                    "already in the library", 0) + 1
            continue
        cls = "" if row.get("_user") else excluded_class(cmd, platform, exclusions or [])
        if cls and cls in drop_classes:
            log.debug("excluded (%s): %r", cls, cmd)
            dropped[cls] = dropped.get(cls, 0) + 1
            continue
        commands.append(cmd)
        if row.get("_user"):
            dropped["user commands added"] = dropped.get("user commands added", 0) + 1
    return commands, dropped


# ── SSH collection ───────────────────────────────────────────────────────────

def _vendor_from_platform(platform: str) -> str:
    for prefix, vendor in _VENDOR_PREFIXES:
        if platform.startswith(prefix):
            return vendor
    return platform.split("_")[0]


def _safe_name(cmd: str, existing: set[str]) -> str:
    """Convert command to a unique filename within `existing`."""
    base = re.sub(r"[^a-zA-Z0-9_-]", "_", cmd)[:60] or "cmd"
    name = base
    n = 1
    while name in existing:
        n += 1
        suffix = f"__{n}"
        name = base[: 60 - len(suffix)] + suffix
    existing.add(name)
    return name


def _write_command_file(device_dir: Path, command: str, raw_output: str,
                        collected_at: str, used_names: set[str]) -> Path:
    name = _safe_name(command, used_names)
    path = device_dir / f"{name}.txt"
    header = (
        f"# command: {command}\n"
        f"# collected_at: {collected_at}\n"
        f"# pre_scrubbed: false\n"
        "\n"
    )
    path.write_text(header + raw_output, encoding="utf-8")
    return path


def _connect_with_retry(device_type: str, host: dict, timeout: int, retries: int):
    from netmiko import ConnectHandler  # type: ignore[import]
    last_exc: Exception | None = None
    kwargs = dict(
        device_type=device_type,
        host=host["ip"],
        port=host["port"],
        username=host["username"],
        password=host["password"],
        timeout=timeout,
        session_timeout=timeout,
    )
    if host.get("secret"):
        kwargs["secret"] = host["secret"]
    for attempt in range(1, retries + 1):
        try:
            return ConnectHandler(**kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                log.warning("%-14s  connect attempt %d/%d failed: %s",
                            host["hostname"], attempt, retries, exc)
                time.sleep(min(2 ** attempt, 10))
    raise last_exc  # type: ignore[misc]


def collect_device(host: dict, commands: list[str], output_dir: Path,
                   collected_at: str, timeout: int = 30, retries: int = 2) -> dict:
    """SSH to one device, run all commands, write output files."""
    try:
        import netmiko  # noqa: F401
    except ImportError:
        raise RuntimeError("netmiko not installed — run: pip install netmiko")

    hostname = host["hostname"]
    device_dir = output_dir / "devices" / hostname
    device_dir.mkdir(parents=True, exist_ok=True)

    platform = host["platform"]
    vendor = _vendor_from_platform(platform)

    meta = {
        "hostname":    hostname,
        "platform":    platform,
        "vendor":      vendor,
        "mgmt_ip":     host["ip"],
        "role":        host["role"],
        "site":        host["site"],
        "environment": host["environment"],
        "collected_at": collected_at,
    }
    (device_dir / "_meta.yaml").write_text(yaml.dump(meta, default_flow_style=False))

    summary = {"hostname": hostname, "ok": 0, "failed": 0, "errors": []}
    device_type = _PLATFORM_TO_NETMIKO.get(platform, platform)

    try:
        conn = _connect_with_retry(device_type, host, timeout, retries)
    except Exception as exc:
        summary["errors"].append(f"connect: {exc}")
        summary["failed"] = len(commands)
        log.error("%-14s  connect failed (after retries): %s", hostname, exc)
        return summary

    # Enter enable mode if secret was provided
    if host.get("secret"):
        try:
            conn.enable()
        except Exception as exc:
            log.warning("%-14s  enable() failed: %s", hostname, exc)

    used_names: set[str] = set()
    try:
        for cmd in commands:
            try:
                output = conn.send_command(cmd, read_timeout=timeout)
                _write_command_file(device_dir, cmd, output, collected_at, used_names)
                summary["ok"] += 1
            except Exception as exc:
                summary["failed"] += 1
                summary["errors"].append(f"{cmd}: {exc}")
                log.debug("%-14s  cmd %r failed: %s", hostname, cmd, exc)
    finally:
        try:
            conn.disconnect()
        except Exception:
            pass

    return summary


# ── Manifest ─────────────────────────────────────────────────────────────────

def _sha256_dir(path: Path) -> str:
    h = hashlib.sha256()
    devices_dir = path / "devices"
    if devices_dir.is_dir():
        for host_dir in sorted(d for d in devices_dir.iterdir() if d.is_dir()):
            for cmd_file in sorted(f for f in host_dir.iterdir()
                                   if f.is_file() and f.suffix == ".txt"):
                h.update(cmd_file.read_bytes())
    return h.hexdigest()


def write_manifest(output_dir: Path, results: list[dict], collected_at: str,
                   bundle_id: str) -> dict:
    hosts_ok   = [r["hostname"] for r in results if r["ok"] > 0]
    hosts_fail = [r["hostname"] for r in results if r["ok"] == 0]
    manifest = {
        "schema_version":  1,
        "bundle_id":       bundle_id,
        "workspace_id":    f"collected_{collected_at.replace(':', '').replace('-', '')[:15]}",
        "collected_at":    collected_at,
        "collector": {
            "name":       COLLECTOR_NAME,
            "version":    COLLECTOR_VERSION,
            "invocation": " ".join(sys.argv),
        },
        "hosts_collected": len(hosts_ok),
        "hosts_failed":    len(hosts_fail),
        "redaction":       {"pre_scrubbed": False},
        "content_sha256":  _sha256_dir(output_dir),
    }
    (output_dir / "manifest.yaml").write_text(
        yaml.dump(manifest, default_flow_style=False, sort_keys=True)
    )
    return manifest


# ── Task discovery ───────────────────────────────────────────────────────────

def list_tasks(tasks_root: Path = Path("tasks")) -> list[str]:
    if not tasks_root.is_dir():
        return []
    names = []
    for child in sorted(tasks_root.iterdir()):
        if not child.is_dir() or child.name == "references":
            continue
        if (child / "hosts.csv").exists():
            names.append(child.name)
    return names


# ── Main ─────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect CLI output from network devices into an OLAV portable bundle",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-t", "--task",
        help="Task profile name - loads tasks/<name>/hosts.csv + tasks/<name>/<platform>.csv")
    parser.add_argument("-l", "--list-tasks", action="store_true",
        help="List task profiles under tasks/ and exit")
    parser.add_argument("-i", "--inventory", default=None,
        help="CSV inventory file (default: tasks/<task>/hosts.csv if --task set, else tasks/hosts.csv)")
    parser.add_argument("-c", "--commands-dir", default=None,
        help="Command directory containing <platform>.csv (default: tasks/<task>/ or tasks/)")
    parser.add_argument("--credentials", default="credentials.env",
        help="Credentials .env file (default: credentials.env)")
    parser.add_argument("-o", "--output-dir",
        help="Bundle output directory (default: output/<task>/YYYY-MM-DD/HHMMSS)")
    parser.add_argument("-p", "--platforms",
        help="Comma-separated platforms to collect (default: all in inventory)")
    parser.add_argument("-H", "--hosts",
        help="Comma-separated hostnames to collect (default: all)")
    parser.add_argument("-w", "--workers", type=int, default=10,
        help="Parallel SSH workers (default: 10)")
    parser.add_argument("-T", "--timeout", type=int, default=30,
        help="Per-command SSH timeout in seconds (default: 30)")
    parser.add_argument("-r", "--retries", type=int, default=2,
        help="SSH connect retries on failure (default: 2)")
    parser.add_argument("--all-commands", "--all", action="store_true",
        dest="all_commands",
        help="collect every command in tasks/references/ for each platform, even "
             "when --task names a task with its own narrower list")
    parser.add_argument("--no-config", action="store_true",
        help="drop config-bearing commands (running-config etc.) from the sweep — "
             "their output carries credentials in plaintext until ingest redacts it")
    parser.add_argument("-n", "--dry-run", action="store_true",
        help="Resolve inventory + commands but do not SSH (no-op preview)")
    args = parser.parse_args(argv)

    if args.list_tasks:
        tasks = list_tasks()
        if not tasks:
            log.info("No tasks found under tasks/ (need tasks/<name>/hosts.csv)")
            return 0
        log.info("Available tasks:")
        for t in tasks:
            log.info("  %s", t)
        return 0

    # Two independent choices, and conflating them was a design error: `--task`
    # says *which devices*, breadth says *how many commands*. Welding "no --task"
    # to "collect everything" left someone with several tasks no way to sweep one
    # of them — they had to spell out `--inventory tasks/<name>/hosts.csv` and
    # hope. `--task X --all-commands` is the sentence they were trying to say.
    #
    #   hosts:     --inventory > --task's hosts.csv > tasks/hosts.csv
    #   commands:  --commands-dir > --all-commands > --task's dir > the library
    #
    # The last fallback keeps a bare `collect.py` sweeping: with no task there is
    # no per-task command set to prefer, and a site visit is the scarce resource.
    task_dir = Path("tasks") / args.task if args.task else None
    if args.inventory:
        inv_path = Path(args.inventory)
    elif task_dir is not None:
        inv_path = task_dir / "hosts.csv"
    else:
        inv_path = DEFAULT_INVENTORY

    if args.commands_dir:
        cmds_dir = Path(args.commands_dir)
    elif args.all_commands or task_dir is None:
        cmds_dir = REFERENCES_DIR
    else:
        cmds_dir = task_dir
    sweeping_the_library = cmds_dir.resolve() == REFERENCES_DIR.resolve()
    creds_path = Path(args.credentials)

    if not inv_path.exists():
        # Carry the remedy, not just the fact. Without a --task there is no task
        # directory to look in, so "not found" leaves a reader with nowhere to go:
        # the default path holds no file in a fresh clone, and nothing on screen
        # says --inventory exists or what the columns are.
        log.error("Inventory not found: %s", inv_path)
        if not args.task:
            log.error("The sweep needs a device list. Either:")
            log.error("    cp %s %s      # then edit it",
                      INVENTORY_TEMPLATE, DEFAULT_INVENTORY)
            log.error("  or point at your own:")
            log.error("    python collect.py --inventory /path/to/hosts.csv")
            log.error("Columns: hostname,ip,platform  (platform is the netmiko "
                      "string, e.g. cisco_ios, juniper_junos)")
        else:
            log.error("Task %r has no hosts.csv — add one, or pass --inventory",
                      args.task)
        return 1
    if not cmds_dir.is_dir():
        log.error("Commands directory not found: %s", cmds_dir)
        return 1

    now = datetime.now(UTC)
    collected_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H%M%S")

    if args.output_dir:
        out_dir = Path(args.output_dir)
    else:
        base = Path("output") / args.task if args.task else Path("output")
        out_dir = base / date_str / time_str
        # Avoid collision if two runs start in same second
        suffix = 1
        while out_dir.exists():
            suffix += 1
            out_dir = base / date_str / f"{time_str}_{suffix}"
    out_dir.mkdir(parents=True, exist_ok=True)

    creds = load_credentials(creds_path)
    all_hosts = load_hosts(inv_path, creds)

    platform_filter = {p.strip().lower() for p in args.platforms.split(",")} if args.platforms else None
    host_filter     = {h.strip()         for h in args.hosts.split(",")}     if args.hosts     else None

    hosts = [h for h in all_hosts
             if (platform_filter is None or h["platform"] in platform_filter)
             and (host_filter is None or h["hostname"] in host_filter)]

    if not hosts:
        log.error("No hosts matched filters — check --platforms / --hosts")
        return 1

    log.info("Inventory: %d/%d devices selected", len(hosts), len(all_hosts))

    # Fail fast: every selected platform must have a command CSV
    blacklist = load_blacklist(Path("blacklist.csv"))
    # Only when the library is the source. A task file is a human's explicit
    # instruction — its `ping 8.8.8.8` is not the library's bare `ping`, and prefix
    # matching would take it anyway. (The README always said "broad sweep only";
    # the code applied it to every task until 2026-08-19.)
    exclusions = load_exclusions(Path("exclusions.csv")) if sweeping_the_library else []
    # Same rule as exclusions: the overlay belongs to the library sweep. A task
    # file is taken literally, so if you want these in a task, put them in it.
    user_cmds = load_user_commands(USER_COMMANDS) if sweeping_the_library else {}
    # `interactive` always: a bare `ping` opens a dialog and the session waits for
    # input until the read timeout, per device, for nothing. `sensitive` only on
    # request — config bodies are most of what a bundle is worth.
    drop_classes = frozenset({"interactive"} | ({"sensitive"} if args.no_config else set()))
    needed = sorted({h["platform"] for h in hosts})
    # A platform is covered when the source has a file for it *or* you have added
    # commands for it. Without the second half, a platform the library never
    # seeded could not be collected at all, which is the case the overlay exists
    # for.
    missing = [p for p in needed
               if not (cmds_dir / f"{p}.csv").exists() and not user_cmds.get(p)]
    if missing:
        log.error("Missing command file(s) in %s: %s", cmds_dir, ", ".join(missing))
        if not sweeping_the_library:
            log.error("Add %s.csv to that task, or pass --all-commands to collect "
                      "every command in tasks/references/ for these platforms",
                      missing[0])
        return 1

    cmd_cache: dict[str, list[str]] = {}
    dropped_total: dict[str, int] = {}
    for h in hosts:
        p = h["platform"]
        if p not in cmd_cache:
            cmd_cache[p], dropped = load_commands(
                cmds_dir, p, blacklist, exclusions, drop_classes,
                user_commands=user_cmds.get(p))
            for cls, n in dropped.items():
                dropped_total[cls] = dropped_total.get(cls, 0) + n
        h["_commands"] = cmd_cache[p]

    # Counted from the plans, not from the file: rows that duplicate a library
    # command add nothing, and reporting the file's row count would overstate it.
    if user_cmds:
        added = dropped_total.pop("user commands added", 0)
        duplicate = dropped_total.pop("already in the library", 0)
        log.info("Added %d command(s) from %s%s", added, USER_COMMANDS,
                 f" ({duplicate} already in the library)" if duplicate else "")
    if dropped_total:
        log.info("Excluded: %s", ", ".join(
            f"{n} {cls}" for cls, n in sorted(dropped_total.items())))
    # Say it once, plainly, before anything is written to disk. The bundle is
    # unredacted until OLAV's ingest scrubs it, and it is about to be copied to
    # a laptop and emailed.
    if not args.no_config and any(
            excluded_class(c, p, exclusions) == "sensitive"
            for p, cmds in cmd_cache.items() for c in cmds):
        log.warning("This sweep collects config bodies — the bundle will contain "
                    "credentials in PLAINTEXT until it is ingested. Treat it as a "
                    "secret in transit and at rest, or re-run with --no-config.")

    if args.dry_run:
        log.info("Dry run — no SSH connections made")
        for h in hosts:
            log.info("  %-14s  platform=%-20s  commands=%d  secret=%s",
                     h["hostname"], h["platform"], len(h["_commands"]),
                     "yes" if h.get("secret") else "no")
        return 0

    # ── Collect ──────────────────────────────────────────────────────────────
    log.info("Starting collection → %s  (workers=%d)", out_dir, args.workers)
    results: list[dict] = []
    bundle_id = str(uuid.uuid4())

    # Always write a manifest on exit, even if interrupted
    def _finalize():
        try:
            write_manifest(out_dir, results, collected_at, bundle_id)
        except Exception as exc:
            log.error("manifest write failed: %s", exc)
    atexit.register(_finalize)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(collect_device, h, h["_commands"], out_dir,
                        collected_at, args.timeout, args.retries): h["hostname"]
            for h in hosts
        }
        for fut in as_completed(futures):
            hostname = futures[fut]
            try:
                r = fut.result()
                results.append(r)
                status = "ok" if not r["errors"] else "partial"
                log.info("  %-14s  ok=%d  failed=%d  [%s]",
                         hostname, r["ok"], r["failed"], status)
            except Exception as exc:
                log.error("  %-14s  EXCEPTION: %s", hostname, exc)
                results.append({"hostname": hostname, "ok": 0, "failed": -1, "errors": [str(exc)]})

    # ── Summary ──────────────────────────────────────────────────────────────
    total_ok     = sum(r["ok"]     for r in results)
    total_failed = sum(r["failed"] for r in results)
    collected = [r["hostname"] for r in results if r["ok"] > 0]
    log.info("Collection complete")
    log.info("  Bundle:    %s", out_dir)
    log.info("  Bundle ID: %s", bundle_id)
    log.info("  Hosts:     %d collected  %d skipped", len(collected), len(hosts) - len(collected))
    log.info("  Commands:  %d ok  %d failed", total_ok, total_failed)
    log.info("")
    log.info("To ingest into OLAV:")
    log.info("  olav --agent netops 'ingest bundle at %s'", out_dir)

    return 0 if total_failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
