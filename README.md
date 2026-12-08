# schedule-sentinel

A cron job that fails silently produces nothing, so you cannot detect it by waiting for output:
declare every scheduled job once in a registry, then check each declaration against reality — the
entry is still on disk, the heartbeat is fresh, the last run did not fail, and the scheduler and the
registry still agree on what runs and when. schedule-sentinel is that registry and that verifier:
open-source, self-hosted cron job monitoring, with no SaaS to ping and nothing to sign up for.

**Prove every scheduled machine is still alive.** One registry for crontab, systemd timers, launchd
and any job runner that writes a JSON state file. Stdlib Python, no dependencies, read-only. Silent
when healthy.

---

## Why

A security scan on one of my servers died for **17 days** and nothing noticed.

A crontab edit had left it pointing at a path that no longer existed. Every fire failed instantly:
no output, no alert, no trace. The monitoring was fine — nothing was broken *in* the job, because
the job never started. What was missing was anything responsible for noticing that a machine which
used to run had stopped running.

That failure has a general shape, and it is worth naming:

> **A checker that never fires is indistinguishable from a healthy system.**

Silence is the default output of both a working schedule and a dead one. Any monitoring built only
on what jobs *emit* inherits this blind spot. The only way out is to declare what is supposed to
exist, and then check that it does.

This matters more once agents are involved. An autonomous system that runs on a schedule and has
gone quiet looks exactly like an autonomous system with nothing to report.

## How it works

Every scheduled machine is declared once in a registry file. The verifier runs four checks:

**1. The entry still exists.** The cheapest check, and the one that would have caught my 17-day
outage on day one — the registered executable was simply not there any more.

**2. The heartbeat is fresh.** The machine actually ran inside its tolerance, and where the
scheduler records status, its last run did not fail. Catches both "scheduled but erroring" and
"quietly unscheduled".

**3. Drift, in both directions.** A registry entry the scheduler no longer has — *lost
registration*, which is what a `crontab -l | ... | crontab -` pipe does when it drops a line. And a
scheduler entry the registry does not know about — an **unowned machine**, which is how a blind
spot accumulates in the first place: it runs, it may even fail, and nothing says who cares.

The second direction is the one people forget. It is also the one that keeps the registry honest:
an entry can only fall out of date silently if nothing compares it to what is actually scheduled.

**4. The schedule still matches.** The registry says daily, the scheduler still runs it weekly.
Registry and scheduler state usually change through different hands, and without this check the
only symptom is a `stale` finding days later that points at the job instead of at the mismatch.

## Install

```bash
pip install schedule-sentinel        # or: pipx install schedule-sentinel
schedule-sentinel --version
schedule-sentinel --registry registry.json --host "$(hostname)"
```

Python 3.9 or newer. It imports only the standard library and never writes anything. On a box
without pip it is still a single file you can copy:

```bash
curl -o schedule_sentinel.py https://raw.githubusercontent.com/yagebin79386/schedule-sentinel/main/src/schedule_sentinel/__init__.py
python3 schedule_sentinel.py --registry registry.json --host "$(hostname)"
```

## Usage

```bash
schedule-sentinel --registry registry.json --host "$(hostname)"
```

`python -m schedule_sentinel` does the same thing. Add `--jobs-state PATH` for a job runner's state
file (or set `jobs_state_path` in the registry), and `--verbose` to list machines skipped because
they belong to another host.

Exit codes: **0** no findings, **1** findings printed, **2** the registry itself was unreadable.
Findings go to stdout, one per line, as `SEVERITY<TAB>text` — easy to append to a daily health
report:

```
RED	security-scan: entry missing — /usr/local/bin/scan-all.sh (registered by crontab, will fail every fire)
RED	digest-agent: stale — last ran 190h ago, tolerance 204h
WARN	unregistered crontab line: 0 4 * * * /opt/rogue/thing.sh
WARN	nightly-backup: schedule drift — registry '0 3 * * *', crontab runs '0 5 * * *'
```

A healthy run prints nothing at all. That is deliberate: a check that produces output on a clean
day trains its reader to skip it, and a check people skip is not a check.

Run it from whatever already reports to you — a daily health script, a CI job, a systemd timer.

## The registry

One entry per scheduled machine. See [`examples/registry.example.json`](examples/registry.example.json)
and the JSON Schema, [`registry.schema.json`](src/schedule_sentinel/registry.schema.json), which
ships inside the package so your editor can validate against the installed version:

```bash
python -c "from importlib.resources import files; print(files('schedule_sentinel').joinpath('registry.schema.json').read_text())" > registry.schema.json
```

```json
{
  "settings": {
    "jobs_state_path": "/var/lib/myrunner/jobs.json",
    "owned_timer_prefixes": ["acme-"]
  },
  "machines": [
    {
      "id": "security-scan",
      "scheduler": "crontab",
      "host": "server-1",
      "entry": "/usr/local/bin/scan-all.sh",
      "schedule": "0 4 * * *",
      "purpose": "Daily dependency and secret scan across deployed services.",
      "heartbeat": {"kind": "unix_ts_file", "path": "/var/lib/scan/last_success", "max_age_hours": 30},
      "consumers": ["security alert channel"]
    }
  ]
}
```

Two required fields exist for human reasons rather than mechanical ones:

- **`purpose`** — an entry nobody can explain is an entry nobody will maintain.
- **`consumers`** — who actually uses the output. `"none"` is a valid answer, and writing it down is
  exactly what makes a dead-end lane visible as data instead of quietly consuming resources forever.

### Heartbeat kinds

| kind | proves liveness from | use when |
|---|---|---|
| `file_mtime` | mtime of a file the job touches | the job writes a log or artifact |
| `unix_ts_file` | epoch seconds written into a file | the job can stamp success explicitly |
| `json_jobs` | a job runner's JSON state file | your runner records `last_run_at` / `last_status` |
| `systemd_timer` | `LastTriggerUSec` of the unit | systemd timers |
| `none` | nothing — declared unobservable | best-effort machines you accept not supervising |

`json_jobs` reads any runner that writes a JSON list of jobs carrying `name`, and optionally
`enabled`, `last_status`, `last_run_at`, `created_at`, `last_error`, `schedule`. A bare list,
`{"jobs": [...]}` and `{"jobs": {id: job}}` all parse.

### Tolerances

`max_age_hours` should sit **above one period**. A weekly job needs more than 168 hours or every
ordinary late fire alerts, and a check that cries wolf gets muted — which returns you to the exact
condition this tool exists to prevent.

### Schedules

`schedule` is optional. When it is a 5-field cron expression or `every N[m|h]`, the verifier
compares it with what the scheduler actually runs — the crontab line that invokes `entry`, or the
`schedule` a JSON job runner records (a cron string, `{"expr": "..."}` or
`{"kind": "interval", "minutes": N}`) — and reports `schedule drift` when they disagree.
Expressions are compared as written, ignoring whitespace and case, so use the same form in both
places: `1` and `mon` are not treated as equal. Anything else, like `weekly, after the backup`,
stays documentation and is never guessed at. Liveness is still judged by the heartbeat.

## Design notes

Patterns this codifies, useful even if you never run this program:

- **Discriminate, don't just check.** Every check here has a test that it fires when broken *and* a
  test that it stays quiet when healthy. A monitor without the second test can be permanently
  broken and look perfect.
- **Never-ran is judged against registration time.** A job added an hour ago has not missed
  anything yet. Reporting it as dead would be the fastest way to teach someone to ignore the tool.
- **Unobservable is not healthy.** Machines on another host are skipped *explicitly* and listed by
  `--verbose`, never silently counted as passing.
- **Flag only what you own.** Drift detection ignores timers outside `owned_timer_prefixes`.
  Reporting the distribution's own timers would bury the one line that matters.
- **Compare only what is comparable.** Schedule drift checks cron expressions and fixed intervals.
  Prose cadences and `@daily`-style macros are skipped rather than parsed into a guess, because a
  guessed mismatch is a false alarm.
- **Freeze the verifier.** If autonomous agents can edit their own supervisor, they can relax a
  tolerance or drop an entry and make their own breakage invisible. This file should sit in
  whatever tier of your system humans control.

## Tests

```bash
pip install -e ".[dev]" && pytest
```

Mostly about discrimination — see the note at the top of the test module.

## Provenance

Extracted by [Ruiqi Tan](https://siliconawakening.tech/ruiqi-tan) from the operations layer of
[Silicon Awakening](https://siliconawakening.tech), where it
supervises around thirty scheduled machines across several schedulers. Generalised for release: the
in-house job runner became the `json_jobs` adapter, and host identity became a flag.

MIT licensed.
