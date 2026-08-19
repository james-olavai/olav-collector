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

That is also why breadth is cheap: a site visit is the scarce resource, disk is
not, and what OLAV cannot parse yet is the input the learner works from. So
`--all-commands` collects the whole library for each platform, and it is the
default when you have not named a task.

**Two independent choices**, and the flags say which is which:

| | `--task <name>` | `--inventory <file>` | neither |
|---|---|---|---|
| **which devices** | `tasks/<name>/hosts.csv` | that file | `tasks/hosts.csv` |

| | the task's own list | `--all-commands` | no task named |
|---|---|---|---|
| **which commands** | `tasks/<name>/<platform>.csv` | the whole library | the whole library |

```bash
python collect.py --task site-a                  # site-a's devices, site-a's commands
python collect.py --task site-a --all-commands   # site-a's devices, everything
python collect.py                                # tasks/hosts.csv, everything
```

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

## The whole workflow, end to end

Two machines. This one reaches the devices and knows nothing else; the other one
has the parsers, the database and the agent. Nothing but a directory of text moves
between them.

### On the jump host — collect

```bash
pip install -r requirements.txt          # netmiko + pyyaml, nothing else
$EDITOR credentials.env                  # DEFAULT_USERNAME / PASSWORD / SECRET
cp tasks/hosts.csv.example tasks/hosts.csv
$EDITOR tasks/hosts.csv                  # hostname,ip,platform  (one row per device)

python collect.py --dry-run              # command counts per device, no SSH
python collect.py                        # the sweep
```

With no `--task` this collects the whole command library for each device's
platform — the same thing `--all-commands` does when you *do* name a task. The
library lists 145 commands for `cisco_ios` and 23 for
`juniper_junos`; the plan comes out at **143** and **23** because `ping` and
`traceroute` are dropped (they open an interactive dialog — see Exclusions). The
run prints one warning if config bodies are in the plan; `--no-config` drops those
too, taking `cisco_ios` to 138.

`--dry-run` prints the per-device count first, which is the cheap way to see what
a sweep will actually do before it touches anything.

The result is a bundle directory: `output/<date>/<time>/` with `manifest.yaml`
and one `.txt` per command per device.

### Move it

```bash
scp -r output/2026-08-19/041302 you@workstation:~/captures/acme/
```

Nothing else needs to travel. **No templates, no parsers, no OLAV** — see
[It collects raw text and never parses it](#olav-collector) above. Treat the
directory as sensitive until it has been ingested: it is unredacted at this point.

### On the work machine — land it

Install the skill pack once (`olav-skills`, published separately):

```bash
python -m venv .venv && . .venv/bin/activate
pip install ./runtime                            # the pack carries its library
cp -r skills/* ~/.claude/skills/
export OLAV_HOME=~/work/acme                     # the project root, not its .olav
```

Then land the bundle:

```bash
echo '{"path": "~/captures/acme/041302"}' \
  | python ~/.claude/skills/importer/scripts/ingest_snapshot.py
```

The import report tells you what became structured and what did not:

```
devices 2 | landed 166 | parsed 7 | unparsed 159
by reason {'parser_no_match': 155, 'no_parser_registered': 4}
learn queue:
  recipe  juniper_junos  show bgp summary        x1
  recipe  cisco_ios      show ip ospf neighbor   x1
  -       cisco_ios      show access-list        x1
```

A low parse ratio on a first sweep is expected, not a failure. Everything landed
in `raw_output_store` whether it parsed or not, which is what makes the next step
possible without coming back here.

### Ask questions

```bash
echo '{"query": "which devices are in the snapshot"}' \
  | python ~/.claude/skills/analyzer/scripts/execute_sql.py
echo '{}' | python ~/.claude/skills/topology/scripts/query_topology.py
```

In Claude Code you would not type these — you ask in words and the skill runs
them. The commands are what it runs.

### Close the gaps — and this is the part that matters

The learn queue is a work list, ordered so that commands a topology recipe
declares come first (they become queryable views the moment they parse). For each
one:

```bash
# 1. what to write, from output already in the database
echo '{"platform":"cisco_ios","command":"show access-list",
       "samples":[{"device":"R2","raw_output":"<raw text>"}]}' \
  | python ~/.claude/skills/learner/scripts/prepare_learn.py

# 2. you write the TextFSM template the prompt asks for, then:
echo '{"platform":"cisco_ios","command":"show access-list",
       "parser_response":"# OLAV_DSL: textfsm\nValue ...",
       "samples":[...]}' \
  | python ~/.claude/skills/learner/scripts/finish_learn.py
```

`finish_learn` validates the template against every sample and freezes it to
`$OLAV_HOME/.olav/templates/<platform>/<command>.textfsm`. **Re-run the import and
the same bundle now parses more** — the raw text never left, so a parser written
today applies to output collected weeks ago. That is the whole reason this
collector does not parse.

One caveat worth knowing: a TextFSM template goes live immediately, fitted to
however many samples you gave it. Only low-sample *Python* parsers are held for
review. Pass every sample you have.

## Directory structure

```
olav-collector/
├── collect.py
├── credentials.env          # DEFAULT_USERNAME / DEFAULT_PASSWORD / DEFAULT_SECRET
├── blacklist.csv            # never run these — every task, no exceptions
├── exclusions.csv           # broad sweep only: interactive + sensitive classes
├── user_commands.csv.example # copy to user_commands.csv — your own additions
├── tasks/
│   ├── hosts.csv.example    # copy to tasks/hosts.csv — the default sweep's device list
│   ├── references/          # the command library — what the default sweep reads
│   ├── olav-default/        # generated: the small set OLAV can already parse
│   └── sample/              # an example task — deliberately narrow, ~8 commands
└── output/                  # bundles (auto-created)
```

`tasks/references/` used to be described as templates to copy into a task
directory before use. It is not: it *is* the default source, and nothing needs
copying. Write your own `tasks/<name>/` only when you want a **narrower** set than
the library.

## Inventory — where the device list goes

| You run | Inventory read from |
|---|---|
| `collect.py` (the default sweep) | `tasks/hosts.csv` |
| `collect.py --inventory <file>` | that file, anywhere on disk |
| `collect.py --task <name>` | `tasks/<name>/hosts.csv` |

A fresh clone has no `tasks/hosts.csv` — copy the template and edit it:

```bash
cp tasks/hosts.csv.example tasks/hosts.csv
```

Comment lines (`#`) are ignored, including above the header, so you can annotate
the file and comment out a device you want skipped this run.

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
library** (69 platforms; the `cisco_ios` file lists 145 commands, of which 143
survive the filters below). Name a task to collect a narrower set instead:

```bash
python collect.py                              # everything in the library
python collect.py --no-config                  # …minus config bodies
python collect.py --task olav-default          # the small OLAV-derived set
python collect.py --task site-a --all-commands # those devices, everything
```

`tasks/references/` is a plain command library, seeded once from the ntc-templates
index. That is where the list came from, not a rule the collector enforces: it never
consults ntc-templates, nothing regenerates the files, and **a command with no
template anywhere still gets collected** — unparsed output lands in
`raw_output_store`, which is what the learner works from.

So `--all-commands` means "every row in `tasks/references/<platform>.csv`", not
"everything ntc-templates supports". As shipped those are the same set minus the
exclusions below; after you edit it, yours is the one that counts.

## Adding your own commands — `user_commands.csv`

```bash
cp user_commands.csv.example user_commands.csv
```

```csv
platform,command,note
cisco_ios,show ip nat statistics,NAT counters for the migration audit
juniper_junos,show security policies hit-count,SRX policy usage
```

A separate file rather than editing the library, for two reasons: `tasks/references/`
is shipped and tracked, so your estate's additions would collide with a `git pull`;
and a platform the library never seeded has nowhere to put them at all. This file is
gitignored and merged on top.

| | |
|---|---|
| **when it applies** | the library sweep — a bare `collect.py`, or `--task X --all-commands` |
| **when it does not** | a task's own `<platform>.csv`, which is taken literally. Add them there too if you want them in a narrow task. |
| **exclusions** | not applied — your row is an explicit instruction. The blacklist still is: never-run is never-run. |
| **duplicates** | a command the library already lists is a no-op, not a second collection |
| **unseeded platforms** | a platform with only overlay rows works; you do not need a `<platform>.csv` at all |

The run says what it did, counted from the plan rather than the file:

```
Added 1 command(s) from user_commands.csv (1 already in the library)
```

## Exclusions — `exclusions.csv`

Applies only when the library is the command source — a bare `collect.py` or
`--all-commands`. A task file you wrote is taken literally: its `ping 8.8.8.8` is
not the library's bare `ping`, and prefix matching would have taken it too. Two
classes:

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
  --all-commands    Use the whole tasks/references/ library instead of the task's
                    own command list  (alias: --all; implied with no --task).
                    user_commands.csv is merged in when this is the source.
  --list-tasks      List available task profiles under tasks/ and exit
  --inventory       CSV inventory file  (default: tasks/hosts.csv, or
                    tasks/<task>/hosts.csv with --task)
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

To import it, see [On the work machine — land it](#on-the-work-machine--land-it):
the bundle path goes to `importer/scripts/ingest_snapshot.py` in the `olav-skills`
pack, or to `olav --agent netops` on a full OLAV host.
