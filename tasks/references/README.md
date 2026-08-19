# references — the command library

One CSV per platform, one command per row. This is what the broad sweep collects
when you run `collect.py` without `--task`.

## It is a list of commands, not a list of templates

The rows were seeded once from the ntc-templates index, which is why there are 69
platforms here and why the command spellings look like a parser author's. That
provenance no longer means anything: **the collector never parses**, so it has no
opinion about whether a command has a template behind it.

The consequences are all in your favour:

* **Add a row and it gets collected.** No template required, nothing to install,
  nothing to regenerate. If OLAV cannot parse it yet, the raw text still lands in
  `raw_output_store` and the learner can be pointed at it later.
* **This file never goes stale.** An ntc-templates release does not change what
  you can collect; it changes what the *ingesting* machine can parse — including
  parsing output you collected months earlier.
* **Delete rows freely.** A platform CSV is yours to trim for your estate.

## What is filtered out of the sweep

* `../../blacklist.csv` — commands that must never run anywhere (config mode,
  reload, erase, clear, debug). Applies to every task, not just this one.
* `../../exclusions.csv` — `interactive` (a bare `ping` opens a dialog and hangs
  the session until timeout) and `sensitive` (config bodies, kept unless you pass
  `--no-config`).

If you add a bare `ping` or `traceroute` for a new platform, add the matching
`interactive` row too — there is a test in the olav repo that fails if you don't.

## Platforms

69 files. A platform with no CSV here simply has no seeded list; write one and it
works like any other.
