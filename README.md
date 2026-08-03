# olav-collector

Standalone SSH collector for OLAV. Runs on a jump host or any machine that
can reach your network devices. Requires Python 3.9+ and pip.

Produces a §3-compliant portable bundle that OLAV's `ingest_snapshot` can import.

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

Reference templates are in `tasks/references/<platform>.csv` — copy to your task directory before use.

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
  --commands-dir    Command directory override  (default: tasks/<task>/)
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
