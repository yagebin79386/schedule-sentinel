# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] — Unreleased

First release on PyPI. Until now the verifier was a single script copied from this repository;
this release packages it and adds one check.

### Added

- `pip install schedule-sentinel` installs a `schedule-sentinel` command (also runnable as
  `python -m schedule_sentinel`), with `--version`. No runtime dependencies; Python 3.9 or newer.
- A fourth check, **schedule drift**: a machine's `schedule` is compared with what the scheduler
  actually runs — the crontab line that invokes its `entry`, or the `schedule` a JSON job runner
  records (a cron string, `{"expr": ...}` or `{"kind": "interval", "minutes": N}`) — and a
  disagreement is reported as a `WARN`. Only 5-field cron expressions and `every N[m|h]` are
  compared; prose and `@daily`-style macros are skipped rather than guessed at. Ported from the
  private verifier this project was extracted from, where it was added after the extraction.
- The registry JSON Schema ships inside the package as `schedule_sentinel/registry.schema.json`,
  and that is now the only copy.
- A `py.typed` marker.
- Tests that pin the schema's scheduler and heartbeat-kind lists to the verifier's, the command
  line's exit codes, and the version against `pyproject.toml` and this changelog.
- CI on Python 3.9–3.13, and a publish workflow that tests the built wheel and uploads it with PyPI
  Trusted Publishing, so no API token is stored in the repository.

### Changed

- The module moved from `schedule_sentinel.py` at the repository root to
  `src/schedule_sentinel/__init__.py`. The three existing checks are unchanged, and
  `import schedule_sentinel` exposes the same names as before. The file still runs on its own as a
  copied script; the README shows how.
- `main()` takes an optional argument list, so it can be called in-process.
- The schema moved from `schema/registry.schema.json`, and its `$id` follows it.

[0.1.0]: https://github.com/yagebin79386/schedule-sentinel/releases/tag/v0.1.0
