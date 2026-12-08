"""schedule-sentinel — prove every scheduled machine is still alive.

A checker that never fires is indistinguishable from a healthy system. That is
the whole problem this tool exists for: scheduled work fails silently, and the
absence of an alert is not evidence that anything ran.

The origin was a security scan that died for 17 days without anyone noticing.
A crontab edit left it pointing at a path that had stopped existing, so every
fire failed instantly and produced nothing — no output, no alert, no trace.
Nothing in the system was responsible for noticing that a machine which used
to run had stopped running.

The fix is a registry plus a verifier. Every scheduled machine is declared once
in a registry file, and this program proves each declaration still matches
reality. It is read-only and prints nothing when everything is healthy, so it
can run from a daily health check without teaching the reader to ignore it.

Four checks, in the order they catch things:

  1. entry exists — the registered executable is still on disk. The cheapest
     check, and the one that would have caught the 17-day outage on day one.
  2. heartbeat fresh — the machine actually ran inside its tolerance, and where
     the scheduler records status, its last run did not fail. Catches both
     "scheduled but erroring" and "quietly unscheduled".
  3. drift, both directions — a registry entry the scheduler no longer has
     (lost registration: a `crontab -l | ... | crontab -` pipe has dropped
     lines before), and a scheduler entry the registry does not know about
     (an unowned machine, which is a supervisor blind spot).
  4. schedule drift — the registry's cadence and the scheduler's disagree
     (the registry moved a job to daily, the live job stayed weekly). Only
     comparable schedules are compared: 5-field cron expressions and
     `every N[m|h]`; prose is skipped rather than guessed at.

Exit codes: 0 = no findings, 1 = findings printed, one per line as
`SEVERITY<TAB>text`. 2 = the registry itself could not be read.

Freeze this file. It is the thing that decides whether a dead machine gets
noticed, so an agent able to relax a tolerance or drop an entry can make its
own breakage invisible.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

__version__ = "0.1.0"

RED, WARN = "RED", "WARN"

#: Heartbeat kinds this verifier knows how to prove.
HEARTBEAT_KINDS = {"json_jobs", "file_mtime", "unix_ts_file", "systemd_timer", "none"}

#: Schedulers a machine may be registered with.
SCHEDULERS = {"crontab", "systemd-timer", "json-scheduler", "launchd", "other"}


# ── scheduler readers ──────────────────────────────────────────────────────

def read_json_jobs(path: Path | None) -> dict[str, dict[str, Any]]:
    """{job_name: job} from a scheduler's JSON state file; {} when unreadable.

    Accepts the three shapes job runners actually write: a bare list of job
    objects, {"jobs": [...]}, or {"jobs": {id: job}}. Each job is expected to
    carry `name`, and optionally `enabled`, `last_status`, `last_run_at`,
    `created_at` (ISO-8601), `last_error` and `schedule` (a cron string,
    {"expr": "..."}, or {"kind": "interval", "minutes": N}).
    """
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text())
    except Exception:
        return {}
    if isinstance(raw, dict):
        raw = raw.get("jobs", raw)
        raw = list(raw.values()) if isinstance(raw, dict) else raw
    if not isinstance(raw, list):
        return {}
    return {j["name"]: j for j in raw if isinstance(j, dict) and j.get("name")}


def crontab_lines() -> list[str]:
    """Active crontab entries, minus comments and environment assignments."""
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                             timeout=10)
        if out.returncode != 0:
            return []
        return [ln for ln in out.stdout.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
                and "=" not in ln.split()[0]]
    except Exception:
        return []


def timer_last_trigger(unit: str) -> float | None:
    """Epoch seconds of a systemd timer's last fire; None if unknown or never."""
    try:
        out = subprocess.run(
            ["systemctl", "show", unit, "-p", "LastTriggerUSec", "--value"],
            capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    val = (out.stdout or "").strip()
    if not val or val in {"0", "n/a"}:
        return None
    try:  # systemd prints a human date; ask date(1) to parse it back
        parsed = subprocess.run(["date", "-d", val, "+%s"],
                                capture_output=True, text=True, timeout=10)
        return float(parsed.stdout.strip()) if parsed.returncode == 0 else None
    except Exception:
        return None


def active_timer_units() -> set[str]:
    try:
        out = subprocess.run(
            ["systemctl", "list-timers", "--all", "--no-pager", "--no-legend"],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return set()
    return {tok for line in out.stdout.splitlines()
            for tok in line.split() if tok.endswith(".timer")}


def parse_ts(value: str | None) -> float | None:
    """ISO-8601 → epoch seconds; None when absent or unparseable."""
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


# ── checks ─────────────────────────────────────────────────────────────────

def check_machine(m: dict[str, Any], jobs: dict[str, dict], now: float,
                  findings: list[tuple[str, str]], host: str) -> None:
    """Prove one machine is alive. Appends findings; silence means healthy."""
    mid = m["id"]
    if m.get("host") != host:
        return  # not observable from here — surfaced by --verbose instead

    entry = m.get("entry")
    if entry and not Path(entry).exists():
        findings.append((RED, f"{mid}: entry missing — {entry} (registered by "
                              f"{m.get('scheduler')}, will fail every fire)"))

    hb = m.get("heartbeat") or {}
    kind = hb.get("kind")
    max_age = hb.get("max_age_hours")
    if kind in (None, "none") or max_age is None:
        return
    limit = float(max_age) * 3600.0

    if kind == "json_jobs":
        job = jobs.get(hb.get("job", mid))
        if job is None:
            findings.append((RED, f"{mid}: not registered with the scheduler "
                                  f"(job '{hb.get('job', mid)}' absent) — lost "
                                  f"registration or renamed"))
            return
        if not job.get("enabled", True):
            findings.append((WARN, f"{mid}: scheduler job is disabled"))
            return
        status = job.get("last_status")
        last = parse_ts(job.get("last_run_at"))
        if last is None:
            # Never fired: judge against creation time, so a job registered an
            # hour ago is not reported as dead before its first scheduled run.
            # Reporting it would train the reader to ignore this check.
            created = parse_ts(job.get("created_at"))
            if created is not None and (now - created) > limit:
                findings.append((RED, f"{mid}: never ran since registration "
                                      f"{int((now - created) / 3600)}h ago"))
            return
        age_h = int((now - last) / 3600)
        if status and status != "ok":
            findings.append((RED, f"{mid}: last run FAILED (status={status}, "
                                  f"{age_h}h ago) — "
                                  f"{str(job.get('last_error') or '')[:120]}"))
        elif (now - last) > limit:
            findings.append((RED, f"{mid}: stale — last ran {age_h}h ago, "
                                  f"tolerance {max_age}h"))
        return

    if kind in ("file_mtime", "unix_ts_file"):
        path = Path(hb["path"])
        if not path.exists():
            findings.append((RED, f"{mid}: heartbeat file missing — {path}"))
            return
        if kind == "file_mtime":
            last = path.stat().st_mtime
        else:
            try:
                last = float(path.read_text().strip())
            except Exception:
                findings.append((RED, f"{mid}: heartbeat file unreadable — {path}"))
                return
        if (now - last) > limit:
            findings.append((RED, f"{mid}: stale — heartbeat "
                                  f"{int((now - last) / 3600)}h old, tolerance "
                                  f"{max_age}h ({path})"))
        return

    if kind == "systemd_timer":
        unit = hb.get("unit") or m.get("unit")
        last = timer_last_trigger(unit)
        if last is None:
            findings.append((WARN, f"{mid}: timer {unit} has never fired "
                                   f"(or is not loaded)"))
            return
        if (now - last) > limit:
            findings.append((RED, f"{mid}: stale — timer {unit} last fired "
                                  f"{int((now - last) / 3600)}h ago, tolerance "
                                  f"{max_age}h"))
        return

    findings.append((WARN, f"{mid}: unknown heartbeat kind '{kind}'"))


def check_drift(machines: list[dict], jobs: dict[str, dict],
                findings: list[tuple[str, str]],
                owned_timer_prefixes: tuple[str, ...] = ()) -> None:
    """Machines the scheduler runs that the registry does not know about.

    This is the direction people forget. An unowned job is how a blind spot
    accumulates in the first place: it runs, it may even fail, and no entry
    anywhere says who cares.
    """
    known_jobs = {(m.get("heartbeat") or {}).get("job") or m["id"]
                  for m in machines if m.get("scheduler") == "json-scheduler"}
    for name, job in jobs.items():
        if name not in known_jobs and job.get("enabled", True):
            findings.append((WARN, f"unregistered scheduler job '{name}' — add "
                                   f"it to the registry or remove the job"))

    registered_entries = [m.get("entry") for m in machines
                          if m.get("scheduler") == "crontab"]
    for line in crontab_lines():
        if not any(e and e in line for e in registered_entries):
            findings.append((WARN, f"unregistered crontab line: {line.strip()[:110]}"))

    # Only timers we claim. Flagging the distribution's own timers would bury
    # the one line that matters under apt-daily and friends.
    if owned_timer_prefixes:
        known_units = {(m.get("heartbeat") or {}).get("unit") or m.get("unit")
                       for m in machines if m.get("scheduler") == "systemd-timer"}
        for unit in active_timer_units():
            if unit.startswith(owned_timer_prefixes) and unit not in known_units:
                findings.append((WARN, f"unregistered systemd timer: {unit}"))


_CRON_EXPR = re.compile(r"^\S+(\s+\S+){4}$")
_EVERY = re.compile(r"^every\s+(\d+)\s*([mh])$")


def _norm_schedule(text: Any) -> str | None:
    """Comparable form of a schedule, or None for prose ('weekly Mon …').

    5-field cron expressions compare verbatim, whitespace-collapsed and
    lower-cased; 'every 6h' and 'every 360m' both become 'every 360m'.
    """
    if not text:
        return None
    text = " ".join(str(text).split()).lower()
    m = _EVERY.match(text)
    if m:
        n = int(m.group(1)) * (60 if m.group(2) == "h" else 1)
        return f"every {n}m"
    return text if _CRON_EXPR.match(text) else None


def _job_schedule(job: dict[str, Any]) -> str | None:
    """The cadence a job runner reports for one job, if comparable."""
    sched = job.get("schedule")
    if isinstance(sched, dict):
        if sched.get("kind") == "interval" and sched.get("minutes"):
            try:
                return f"every {int(sched['minutes'])}m"
            except (TypeError, ValueError):
                return None
        return _norm_schedule(sched.get("expr") or sched.get("display"))
    return _norm_schedule(job.get("schedule_display") or sched)


def _crontab_schedule(line: str) -> str | None:
    """The five time fields of a crontab line; None for @-macros."""
    fields = line.split()
    if len(fields) < 6 or fields[0].startswith("@"):
        return None
    return _norm_schedule(" ".join(fields[:5]))


def check_schedule_drift(machines: list[dict], jobs: dict[str, dict],
                         findings: list[tuple[str, str]], host: str) -> None:
    """The registry says one cadence, the scheduler runs another.

    The registry once moved a weekly job to daily and tightened its tolerance,
    but the live job stayed weekly: job-runner state sits outside whatever
    deploys the registry, and nothing compared the two. The only symptom was a
    'stale' RED days later that pointed at the job, not at the mismatch.
    Prose schedules are skipped rather than guessed at.
    """
    crontab: list[str] | None = None
    for m in machines:
        if m.get("host") != host:
            continue
        want = _norm_schedule(m.get("schedule"))
        if want is None:
            continue
        mid = m["id"]
        if m.get("scheduler") == "json-scheduler":
            name = (m.get("heartbeat") or {}).get("job") or mid
            job = jobs.get(name)
            have = _job_schedule(job) if job else None
            if have is not None and have != want:
                findings.append((WARN, f"{mid}: schedule drift — registry "
                                       f"'{want}', scheduler job '{name}' runs "
                                       f"'{have}'"))
        elif m.get("scheduler") == "crontab" and m.get("entry") \
                and _CRON_EXPR.match(want):
            if crontab is None:
                crontab = crontab_lines()
            haves = [h for h in (_crontab_schedule(ln) for ln in crontab
                                 if m["entry"] in ln) if h is not None]
            # The same script may be scheduled more than once on purpose, as
            # separate machines; drift only if none of its lines agree.
            if haves and want not in haves:
                findings.append((WARN, f"{mid}: schedule drift — registry "
                                       f"'{want}', crontab runs "
                                       f"'{', '.join(haves)}'"))


# ── entry point ────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="schedule-sentinel",
        description="Prove every registered scheduled machine is still alive.")
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}")
    ap.add_argument("--registry", required=True,
                    help="Path to the registry JSON file.")
    ap.add_argument("--host", required=True,
                    help="Name of THIS host. Machines registered to another "
                         "host are skipped rather than assumed healthy.")
    ap.add_argument("--jobs-state",
                    help="Path to a JSON job-state file, for machines whose "
                         "heartbeat kind is 'json_jobs'.")
    ap.add_argument("--verbose", action="store_true",
                    help="Also list machines skipped because they belong to "
                         "another host.")
    args = ap.parse_args(argv)

    try:
        registry = json.loads(Path(args.registry).read_text())
    except Exception as exc:
        print(f"{RED}\tregistry unreadable ({args.registry}): {exc}")
        return 2

    machines = registry.get("machines") or []
    settings = registry.get("settings") or {}
    prefixes = tuple(settings.get("owned_timer_prefixes") or ())
    jobs_state = args.jobs_state or settings.get("jobs_state_path")

    jobs = read_json_jobs(Path(jobs_state) if jobs_state else None)
    findings: list[tuple[str, str]] = []
    now = time.time()

    for m in machines:
        check_machine(m, jobs, now, findings, args.host)
    check_drift(machines, jobs, findings, prefixes)
    check_schedule_drift(machines, jobs, findings, args.host)

    if args.verbose:
        skipped = [m["id"] for m in machines if m.get("host") != args.host]
        if skipped:
            print(f"(skipped, other hosts: {', '.join(sorted(skipped))})",
                  file=sys.stderr)

    for severity, text in findings:
        print(f"{severity}\t{text}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
