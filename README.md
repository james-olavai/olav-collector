# olav-collector

Standalone SSH collector for OLAV. Runs on a jump host or any machine that
can reach your network devices. Requires Python 3.9+ and pip.

Produces a §3-compliant portable bundle that OLAV's `ingest_snapshot` can import.

**It collects raw text and never parses it.** No ntc-templates, no OLAV, no
parser library to keep in sync on a jump host — the two dependencies are netmiko
and pyyaml, and that is the point. Structure is applied later, on the machine
that ingests the bundle, where the templates live and where a parser learned
tomorrow can be run over output collected today (`raw_output_store` keeps the raw
text, so nothing has to be re-collected).

That is why the default is to collect **everything in the command library**: a
site visit is the scarce resource, disk is not. What OLAV cannot parse yet is not
waste — it is the input the learner works from.

## Installation

**With internet access:**
```bash
pip install -r requirements.txt
```

**Air-gapped / pip blocked (Windows or Linux):**

On a machine with internet access, download the wheels:
```bash
# Linux/Mac (download Windows wheels)
make wheels

# Windows (PowerShell)
.\scripts\download_wheels.ps1
```

Transfer the `wheels\` folder to the target host, then install offline:
```powershell
# Windows
pip install --no-index --find-links wheels\ -r requirements.txt

# Linux
pip install --no-index --find-links wheels/ -r requirements.txt
```

## Quick start

```bash
# 1. Set credentials
notepad credentials.env              # Windows
$EDITOR credentials.env              # Linux

# 2. Create a task directory with inventory and commands
mkdir tasks\tvt
# Add tasks\tvt\hosts.csv  (device inventory)
# Add tasks\tvt\cisco_ios.csv  (commands to run)

# 3. List available tasks (optional)
python collect.py --list-tasks

# 4. Dry run
python collect.py --task tvt --dry-run

# 5. Collect
python collect.py --task tvt

# 5. Transfer bundle to OLAV host and ingest
# copy output\<date>\<time> to olav-host:~/.olav/inbox/
# then on the OLAV host:
olav --agent netops "ingest bundle at ~/.olav/inbox/<date>"
```

## Directory structure

```
olav-collector/
├── collect.py
├── credentials.env          # Default credentials (DEFAULT_USERNAME / DEFAULT_PASSWORD)
├── blacklist.csv            # Global command blacklist (all tasks)
├── tasks/
│   ├── references/          # Command templates (copy to a task dir before use)
│   ├── tvt/
│   │   ├── hosts.csv        # Device inventory for this task
│   │   └── cisco_ios.csv    # Commands for this task
│   └── post_task/
│       ├── hosts.csv
│       └── cisco_ios.csv
└── output/                  # Collection bundles (auto-created)
```

## Inventory — `tasks/<name>/hosts.csv`

| Column | Required | Description |
|---|---|---|
| `hostname` | ✓ | Device name (used as directory name in bundle) |
| `ip` | ✓ | Management IP or FQDN |
| `platform` | ✓ | Netmiko platform string (`cisco_ios`, `juniper_junos`, …) |
| `role` | | Device role (`core`, `border`, `access`, …) |
| `site` | | Site name |
| `environment` | | `lab` / `prod` / `staging` |
| `port` | | SSH port (default: 22) |
| `username` | | Per-device override; falls back to `credentials.env` |
| `password` | | Per-device override; falls back to `credentials.env` |

## Commands — `tasks/<name>/<platform>.csv`

| Column | Description |
|---|---|
| `command` | CLI command to run |

**With no `--task`, the command source is `tasks/references/` — the whole
library** (69 platforms, e.g. 145 commands for `cisco_ios`), minus the blacklist
and the exclusions below. Name a task to collect a narrower set instead:

```bash
python collect.py -i hosts.csv                    # everything in the library
python collect.py -i hosts.csv --no-config        # …minus config bodies
python collect.py --task olav-default -i hosts.csv  # the small OLAV-derived set
```

`tasks/references/` is a plain command library, seeded once from the
ntc-templates index. The collector does not know what a template is — **add a row
and it gets collected**, whether anything can parse it yet or not.

## Exclusions — `exclusions.csv`

Applies to the broad sweep only, not to a task you wrote. Two classes:

| class | Behaviour | Why |
|---|---|---|
| `interactive` | **always** dropped | A bare `ping` opens the extended-ping dialog and the session then waits for input until the read timeout — per device, for nothing. Give it arguments in your own task file. |
| `sensitive` | collected **unless** `--no-config` | Config bodies carry enable secrets, SNMP communities and local users in plaintext. Kept by default because config-bearing analysis is most of what a bundle is for. |

A sweep that includes config bodies says so, once, before it writes anything:

```
WARNING This sweep collects config bodies — the bundle will contain credentials
        in PLAINTEXT until it is ingested. Treat it as a secret in transit and
        at rest, or re-run with --no-config.
```

The bundle is unredacted until OLAV's ingest scrubs it (netconan). Treat the
output directory, and whatever you copy it with, accordingly.

## Blacklist — `blacklist.csv`

Commands to skip during collection. Lives at the project root and applies globally to all tasks.

| Column | Description |
|---|---|
| `platform` | Platform name, or `*` for all |
| `command` | Command to skip |
| `reason` | Why it is blacklisted |

## Options

```
python collect.py [OPTIONS]

  --task            Task profile name (loads tasks/<name>/hosts.csv + tasks/<name>/<platform>.csv)
  --list-tasks      List available task profiles under tasks/ and exit
  --inventory       CSV inventory file override (default: tasks/<task>/hosts.csv)
  --commands-dir    Command directory override  (default: tasks/references/ with no --task)
  --no-config       Drop config-bearing commands (running-config etc.) from the sweep
  --credentials     Credentials .env file       (default: credentials.env)
  --output-dir      Bundle output path          (default: output/<task>/YYYY-MM-DD/HHMMSS)
  --platforms       Filter platforms            (e.g. cisco_ios,juniper_junos)
  --hosts           Filter hostnames            (e.g. R1,R2,SW1)
  --workers         Parallel SSH threads        (default: 10)
  --timeout         Per-command timeout (s)     (default: 30)
  --retries         SSH connect retries on failure (default: 2)
  --dry-run         Show plan without SSH
```

## Bundle format

Output is an OLAV §3-compliant portable bundle:

```
output/2026-05-18/
├── manifest.yaml
└── devices/
    └── R1/
        ├── _meta.yaml
        ├── show_version.txt
        └── show_ip_route.txt
```

Each `*.txt` file has a `# command: ...` header for reliable command recovery.
Pass the output directory path to OLAV's ingest agent to import.
