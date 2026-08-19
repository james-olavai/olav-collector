# olav-default — the default OLAV collection task

**Generated. Do not edit by hand.** Regenerate from the olav repo with:

```bash
uv run python scripts/gen_collector_default_task.py --write
```

## What this is

The commands OLAV can turn into structured data — not everything a
platform can answer. `tasks/references/` lists ~1048 commands across ~20
platforms (what *can* be collected); this set is what *should* be, so a
bundle stays small and its contents are queryable after ingest.

Use it like any other task:

```bash
python collect.py --task olav-default --inventory <your-hosts.csv>
```

`collect.py` reads only the `command` column. The `concept` and `source`
columns are provenance for humans:

| source | meaning |
|---|---|
| `recipe` | a builtin view recipe maps it to a concept — becomes a queryable view |
| `etl` | the ingest ETL consumes it (device identity, interfaces, CDP/LLDP topology, routes, arp) |
| `empirical` | observed parsing successfully in a real database (only with `--from-db`) |

## Coverage

* **arista_eos** — 5 commands (3 etl, 2 recipe)
* **cisco_ios** — 12 commands (8 etl, 4 recipe)
* **juniper_junos** — 8 commands (6 etl, 2 recipe)

Only platforms with builtin view recipes are generated. A platform absent
here can still be collected with a hand-written task; it simply has no
OLAV-derived default yet.

See dev_docs/122 in the olav repo for the derivation and its limits.
