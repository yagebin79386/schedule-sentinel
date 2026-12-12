"""Tests for the registry verifier.

The verifier exists because a machine died for 17 days and nothing was
responsible for noticing. So these tests are mostly about DISCRIMINATION: a
checker that never fires is indistinguishable from a healthy system, which is
the same failure it was built to catch. Every check therefore gets a
fires-when-broken case AND a stays-quiet-when-healthy case.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from importlib.resources import files
from pathlib import Path

import pytest

import schedule_sentinel as sentinel

REPO = Path(__file__).resolve().parents[1]
HOUR = 3600.0
HOST = "server-1"


# ── helpers ────────────────────────────────────────────────────────────────

def run(tmp_path, machines, *, jobs=None) -> list[tuple[str, str]]:
    """Collect findings for one registry, with scheduler state stubbed."""
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text(json.dumps(jobs if jobs is not None else []))
    loaded = sentinel.read_json_jobs(jobs_path)
    findings: list[tuple[str, str]] = []
    now = time.time()
    for m in machines:
        sentinel.check_machine(m, loaded, now, findings, HOST)
    return findings


def machine(**over) -> dict:
    base = {"id": "m1", "scheduler": "json-scheduler", "host": HOST,
            "entry": "/bin/sh",
            "heartbeat": {"kind": "json_jobs", "job": "j1", "max_age_hours": 3}}
    base.update(over)
    return base


def job(**over) -> dict:
    base = {"name": "j1", "enabled": True, "last_status": "ok",
            "last_run_at": _iso(time.time() - HOUR)}
    base.update(over)
    return base


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


# ── check 1: the registered entry point still exists ──────────────────────

def test_missing_entry_fires(tmp_path):
    """The 17-day outage in one assertion: the crontab pointed at a path that
    had stopped existing, every fire failed, nothing noticed."""
    f = run(tmp_path, [machine(entry="/nonexistent/scan.sh")], jobs=[job()])
    assert any(sev == "RED" and "entry missing" in msg for sev, msg in f)


def test_present_entry_is_quiet(tmp_path):
    assert run(tmp_path, [machine()], jobs=[job()]) == []


# ── check 2: heartbeat freshness and last-run status ──────────────────────

def test_error_status_fires(tmp_path):
    f = run(tmp_path, [machine()],
            jobs=[job(last_status="error", last_error="connection refused")])
    assert any(sev == "RED" and "FAILED" in msg for sev, msg in f)


def test_stale_run_fires(tmp_path):
    f = run(tmp_path, [machine()], jobs=[job(last_run_at=_iso(time.time() - 10 * HOUR))])
    assert any(sev == "RED" and "stale" in msg for sev, msg in f)


def test_missing_job_fires(tmp_path):
    """Lost registration — the machine is simply gone from the scheduler."""
    f = run(tmp_path, [machine()], jobs=[])
    assert any(sev == "RED" and "not registered" in msg for sev, msg in f)


def test_disabled_job_warns(tmp_path):
    f = run(tmp_path, [machine()], jobs=[job(enabled=False)])
    assert any(sev == "WARN" and "disabled" in msg for sev, msg in f)


def test_never_ran_but_freshly_registered_is_quiet(tmp_path):
    """A job registered an hour ago has not missed anything yet; reporting it
    would train the reader to ignore this check."""
    f = run(tmp_path, [machine()],
            jobs=[job(last_run_at=None, last_status=None,
                      created_at=_iso(time.time() - HOUR))])
    assert f == []


def test_never_ran_and_long_overdue_fires(tmp_path):
    f = run(tmp_path, [machine()],
            jobs=[job(last_run_at=None, last_status=None,
                      created_at=_iso(time.time() - 100 * HOUR))])
    assert any(sev == "RED" and "never ran" in msg for sev, msg in f)


@pytest.mark.parametrize("kind,writes_ts", [("file_mtime", False), ("unix_ts_file", True)])
def test_file_heartbeats_discriminate(tmp_path, kind, writes_ts):
    hb = tmp_path / "hb"
    m = machine(scheduler="crontab",
                heartbeat={"kind": kind, "path": str(hb), "max_age_hours": 3})

    fresh = time.time() - HOUR
    hb.write_text(str(fresh) if writes_ts else "x")
    os.utime(hb, (fresh, fresh))
    assert run(tmp_path, [m]) == []

    stale = time.time() - 10 * HOUR
    hb.write_text(str(stale) if writes_ts else "x")
    os.utime(hb, (stale, stale))
    f = run(tmp_path, [m])
    assert any(sev == "RED" and "stale" in msg for sev, msg in f)


def test_missing_heartbeat_file_fires(tmp_path):
    m = machine(scheduler="crontab",
                heartbeat={"kind": "file_mtime", "path": str(tmp_path / "gone.log"),
                           "max_age_hours": 3})
    f = run(tmp_path, [m])
    assert any(sev == "RED" and "heartbeat file missing" in msg for sev, msg in f)


def test_other_host_is_not_claimed_as_healthy(tmp_path):
    """A machine we cannot observe must not silently count as passing; it is
    skipped explicitly and surfaced by --verbose instead."""
    m = machine(host="laptop", entry="/nonexistent/on-purpose")
    assert run(tmp_path, [m]) == []


def test_unknown_heartbeat_kind_warns(tmp_path):
    m = machine(heartbeat={"kind": "vibes", "max_age_hours": 3})
    f = run(tmp_path, [m])
    assert any(sev == "WARN" and "unknown heartbeat kind" in msg for sev, msg in f)


# ── check 3: drift, both directions ───────────────────────────────────────

def test_unregistered_job_warns(tmp_path, monkeypatch):
    """A machine running that the registry does not know about — the blind
    spot direction people forget to check."""
    monkeypatch.setattr(sentinel, "crontab_lines", lambda: [])
    monkeypatch.setattr(sentinel, "active_timer_units", lambda: set())
    jobs = {"j1": job(), "ghost": job(name="ghost")}
    findings: list[tuple[str, str]] = []
    sentinel.check_drift([machine()], jobs, findings)
    assert any(sev == "WARN" and "ghost" in msg for sev, msg in findings)


def test_registered_jobs_do_not_warn(tmp_path, monkeypatch):
    monkeypatch.setattr(sentinel, "crontab_lines", lambda: [])
    monkeypatch.setattr(sentinel, "active_timer_units", lambda: set())
    findings: list[tuple[str, str]] = []
    sentinel.check_drift([machine()], {"j1": job()}, findings)
    assert findings == []


def test_unregistered_crontab_line_warns(monkeypatch):
    monkeypatch.setattr(sentinel, "crontab_lines",
                        lambda: ["0 4 * * * /opt/rogue/thing.sh"])
    monkeypatch.setattr(sentinel, "active_timer_units", lambda: set())
    findings: list[tuple[str, str]] = []
    sentinel.check_drift([machine(scheduler="crontab", entry="/opt/known/thing.sh")],
                         {}, findings)
    assert any("unregistered crontab line" in msg for _, msg in findings)


def test_only_owned_timers_are_flagged(monkeypatch):
    monkeypatch.setattr(sentinel, "crontab_lines", lambda: [])
    monkeypatch.setattr(sentinel, "active_timer_units",
                        lambda: {"acme-backup.timer", "apt-daily.timer"})
    findings: list[tuple[str, str]] = []
    sentinel.check_drift([], {}, findings, owned_timer_prefixes=("acme-",))
    msgs = [m for _, m in findings]
    assert any("acme-backup.timer" in m for m in msgs)
    assert not any("apt-daily.timer" in m for m in msgs), \
        "distribution timers are not ours; flagging them trains the reader to ignore drift"


# ── check 4: schedule drift ───────────────────────────────────────────────

def drift(monkeypatch, machines, jobs=(), crontab=()) -> list[tuple[str, str]]:
    monkeypatch.setattr(sentinel, "crontab_lines", lambda: list(crontab))
    findings: list[tuple[str, str]] = []
    sentinel.check_schedule_drift(machines, {j["name"]: j for j in jobs},
                                  findings, HOST)
    return findings


def test_registry_daily_but_job_weekly_is_drift(monkeypatch):
    """The registry moved a job to daily, the live job stayed weekly, and the
    only symptom was a 'stale' RED pointing at the job, not the mismatch."""
    f = drift(monkeypatch, [machine(schedule="0 8 * * *")],
              [job(schedule={"kind": "cron", "expr": "0 8 * * 1"})])
    assert any(sev == "WARN" and "schedule drift" in msg and "'j1'" in msg
               and "0 8 * * 1" in msg for sev, msg in f)


def test_matching_schedules_are_quiet(monkeypatch):
    f = drift(monkeypatch,
              [machine(schedule="0 8 * * *"),
               machine(id="m2", schedule="every 6h",
                       heartbeat={"kind": "json_jobs", "job": "j2", "max_age_hours": 13}),
               machine(id="m3", schedule="*/5 * * * *",
                       heartbeat={"kind": "json_jobs", "job": "j3", "max_age_hours": 1})],
              [job(schedule={"kind": "cron", "expr": "0  8 * * *"}),
               job(name="j2", schedule={"kind": "interval", "minutes": 360}),
               job(name="j3", schedule="*/5 * * * *")])
    assert f == []


def test_prose_schedules_are_not_guessed_at(monkeypatch):
    f = drift(monkeypatch,
              [machine(schedule="weekly Mon 06:50 UTC, chained with x.py")],
              [job(schedule={"kind": "cron", "expr": "55 6 * * 1"})])
    assert f == []


def test_crontab_schedule_drift_discriminates(monkeypatch):
    m = machine(scheduler="crontab", entry="/usr/local/bin/x.sh",
                schedule="*/5 * * * *")
    assert drift(monkeypatch, [m],
                 crontab=["*/5 * * * * /usr/local/bin/x.sh >>/var/log/x 2>&1"]) == []
    # Column-aligned crontabs are common; extra spaces are not drift.
    assert drift(monkeypatch, [m],
                 crontab=["*/5  *  *  *  *   /usr/local/bin/x.sh"]) == []
    f = drift(monkeypatch, [m],
              crontab=["*/15 * * * * /usr/local/bin/x.sh >>/var/log/x 2>&1"])
    assert any(sev == "WARN" and "schedule drift" in msg and "*/15" in msg
               for sev, msg in f)


def test_crontab_entry_scheduled_twice_is_quiet_if_one_line_agrees(monkeypatch):
    """One script, two crontab lines, two registry machines: each machine must
    not be reported against the other's line."""
    m = machine(scheduler="crontab", entry="/usr/local/bin/backup.sh",
                schedule="0 3 * * *")
    assert drift(monkeypatch, [m], crontab=[
        "0 3 * * * /usr/local/bin/backup.sh",
        "0 5 * * 0 /usr/local/bin/backup.sh --full"]) == []


def test_crontab_macros_are_not_guessed_at(monkeypatch):
    m = machine(scheduler="crontab", entry="/usr/local/bin/x.sh",
                schedule="0 0 * * *")
    assert drift(monkeypatch, [m], crontab=["@daily /usr/local/bin/x.sh"]) == []


def test_schedule_drift_skips_other_hosts(monkeypatch):
    f = drift(monkeypatch, [machine(host="laptop", schedule="0 8 * * *")],
              [job(schedule="0 8 * * 1")])
    assert f == []


# ── the shipped example registry ──────────────────────────────────────────

@pytest.fixture(scope="module")
def example() -> dict:
    return json.loads((REPO / "examples" / "registry.example.json").read_text())


def test_example_registry_is_well_formed(example):
    ids = [m["id"] for m in example["machines"]]
    assert len(ids) == len(set(ids)), "duplicate machine ids"
    for m in example["machines"]:
        assert m.get("scheduler") in sentinel.SCHEDULERS
        assert m.get("purpose"), f"{m['id']}: purpose is what makes an entry reviewable"
        assert "consumers" in m, \
            f"{m['id']}: consumers must be stated — 'none' is a valid answer and is " \
            "exactly what makes a dead-end lane visible as data"
        assert (m.get("heartbeat") or {}).get("kind") in sentinel.HEARTBEAT_KINDS


def test_example_tolerances_leave_room_for_one_missed_run(example):
    """A tolerance below one period alerts on every ordinary late fire."""
    for m in example["machines"]:
        hb = m.get("heartbeat") or {}
        if hb.get("kind") == "none":
            continue
        assert hb["max_age_hours"] >= 1.0, f"{m['id']}: tolerance too tight, will cry wolf"


# ── the shipped schema: one copy, inside the package ──────────────────────

@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(files("schedule_sentinel")
                      .joinpath("registry.schema.json").read_text())


def test_schema_ships_inside_the_package(schema):
    assert schema["required"] == ["machines"]


def test_schema_enums_match_what_the_verifier_knows(schema):
    """The schema and the verifier each list schedulers and heartbeat kinds; a
    kind one accepts and the other does not is a registry that validates and
    then gets reported as 'unknown heartbeat kind' — or the reverse."""
    item = schema["properties"]["machines"]["items"]["properties"]
    assert set(item["scheduler"]["enum"]) == sentinel.SCHEDULERS
    assert set(item["heartbeat"]["properties"]["kind"]["enum"]) == sentinel.HEARTBEAT_KINDS


# ── the command line ──────────────────────────────────────────────────────

def _cli(tmp_path, monkeypatch, registry, *extra):
    monkeypatch.setattr(sentinel, "crontab_lines", lambda: [])
    monkeypatch.setattr(sentinel, "active_timer_units", lambda: set())
    path = tmp_path / "registry.json"
    path.write_text(registry if isinstance(registry, str) else json.dumps(registry))
    return sentinel.main(["--registry", str(path), "--host", HOST, *extra])


def test_cli_is_silent_and_exits_0_when_healthy(tmp_path, monkeypatch, capsys):
    hb = tmp_path / "hb"
    hb.write_text("x")
    registry = {"machines": [machine(scheduler="crontab", heartbeat={
        "kind": "file_mtime", "path": str(hb), "max_age_hours": 3})]}
    assert _cli(tmp_path, monkeypatch, registry) == 0
    assert capsys.readouterr().out == ""


def test_cli_prints_findings_and_exits_1(tmp_path, monkeypatch, capsys):
    registry = {"machines": [machine(scheduler="crontab", entry="/nonexistent/x.sh",
                                     heartbeat={"kind": "none"})]}
    assert _cli(tmp_path, monkeypatch, registry) == 1
    assert capsys.readouterr().out.startswith("RED\tm1: entry missing")


def test_cli_exits_2_on_unreadable_registry(tmp_path, monkeypatch, capsys):
    assert _cli(tmp_path, monkeypatch, "{not json") == 2
    assert "registry unreadable" in capsys.readouterr().out


def test_cli_reports_its_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        sentinel.main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"schedule-sentinel {sentinel.__version__}"


# ── release hygiene ───────────────────────────────────────────────────────

def test_the_version_agrees_with_pyproject_and_the_changelog():
    """Two files carry the version by hand and the changelog must document it;
    a release where they disagree publishes one number and claims another."""
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    in_pyproject = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
    assert in_pyproject == sentinel.__version__, \
        f"pyproject says {in_pyproject}, package says {sentinel.__version__}"
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"[{sentinel.__version__}]" in changelog, \
        f"CHANGELOG has no entry for {sentinel.__version__}"


def test_cli_reports_schedule_drift(tmp_path, monkeypatch, capsys):
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text(json.dumps({"jobs": [job(schedule="0 8 * * 1")]}))
    registry = {"machines": [machine(schedule="0 8 * * *")]}
    assert _cli(tmp_path, monkeypatch, registry, "--jobs-state", str(jobs_path)) == 1
    assert "schedule drift" in capsys.readouterr().out
