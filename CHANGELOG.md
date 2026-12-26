# Changelog

Which plugin releases this catalog ships. Format:
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), one dated entry per catalog change.
claude.ai syncs this marketplace only when this repository gets a new commit (see README.md,
Updates), so a plugin release that should reach claude.ai gets a line here.

## 2026-12-26

### Changed

- `usage-audit` now covers a whole audit, not only its figures. The skill leads a session through
  the scope, the usage the telemetry misses, the work each amount belongs to, causes, priced
  alternatives and findings. A new agent, `usage-audit-reviewer`, reads the draft as its customer.
- `usage-audit` figures: several Honeycomb environments in one report, usage recovered from other
  records, cost by piece of work, every large item with who chose its model and whether it was
  asked for, old sessions woken, cost by type of token, and older model versions. Plans and
  results of the earlier version have to be made again.
- `usage-audit`: an optional `[[policy.requested]]` list of sessions someone asked to run on a
  premium model; the report counts their usage apart instead of as outside the policy.

### Added

- `usage-audit`, in this repository: a repeatable audit of Claude Code usage by model from
  Claude Code's metrics in Honeycomb, with a deterministic script, a skill and a helper agent.

## 2026-12-19

### Changed

- `engineering-discipline` ships `main` at
  [0644ca8](https://github.com/pedro-angel/engineering-discipline/commit/0644ca80082b8b621b334dcc2401776bbe13dd41):
  a new skill, `root-cause-before-fix`, for failures outside code (18 skills), and an always-on
  rule that loads it when something went wrong.

## 2026-12-11

### Changed

- `engineering-discipline` ships `main` at
  [0c1638a](https://github.com/pedro-angel/engineering-discipline/commit/0c1638a566878f16447226395177d1c6aa42cb0a):
  a `SessionStart` hook loads `rules/always-on.md` into every session, cloud sessions included.
