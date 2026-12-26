---
name: usage-audit
description: Use when asked to audit Claude subscription or Claude Code usage by model, to check how much premium-model (Fable, Mythos) usage there is and where it comes from, or to repeat an earlier usage audit; needs Claude Code metrics in Honeycomb and Honeycomb's MCP server.
---

# Usage audit

Produces the same report from the same data every time. Every number in the report is computed by
`scripts/usage_audit.py` from query results that it downloads itself; none passes through you.
Your part is to run four fixed queries unchanged and hand their result links to the script.

## What you need

- Claude Code exporting OpenTelemetry metrics to Honeycomb (`claude_code.cost.usage`,
  `claude_code.token.usage`).
- Honeycomb's MCP server, with its `run_query` tool.
- A config file, made from `config.example.toml` in this plugin. Keep the filled-in config and the
  reports outside this plugin: they name your environments and sessions.
- Python 3.11 or later.

`S` below is this plugin's `scripts` folder, next to its `skills` folder (`../../scripts` from this
file); `W` is a working folder of the user's choice.

## Steps

1. **Choose the window.** Ask only if the request leaves it open.
   - `week`: the current weekly window, from the config's weekday and time.
   - `since:<time>`: from a given moment, for example a manual usage reset. A time without an
     offset is read in the config's timezone: `since:2027-01-04T09:30`. When the user has reset
     their usage by hand, this is the window to report; figures for the whole week are then not
     what they asked for.
   - `days:N`: the last N days, at most 60.
2. **Plan.** `python3 S/usage_audit.py plan --config <config> --window <window> --out W/plan.json`.
   `--until <time>` ends the window earlier; it must be in the past.
3. **Run each query unchanged.** For every entry of `queries` in `W/plan.json`, call `run_query`
   with the plan's `environment_slug`, `dataset_slug` and that entry's `query_spec` exactly as
   written. Change nothing: the next step refuses a result whose query differs from the plan.
4. **Record the links at once.** Write `W/urls.json` as `{"<query id>": "<query_result_json URL>"}`
   from each result's metadata. The links expire after about 15 minutes.
5. **Collect.** `python3 S/usage_audit.py collect --plan W/plan.json --urls W/urls.json --out W/results`.
   It downloads each result, checks that Honeycomb ran the planned query (breakdowns, calculations,
   filters, calculated fields, time range, limit) and that no group was cut off by the limit.
   If it fails, read its one-line reason; for a time-range or expired-link failure, plan again
   and repeat steps 3 to 5. Never edit a result file.
6. **Optional titles.** For the largest cloud sessions, the report can show titles. Build
   `W/titles.json` as `{"<ccr.session.id>": "<title>"}` from the session records you can read,
   such as Claude Code on the web's `get_session` with `session_` in place of `cse_`.
7. **Report.** `python3 S/usage_audit.py report --plan W/plan.json --results W/results --config <config> [--titles W/titles.json] --out W/report.md --json W/report.json`.
8. **Answer.** Lead with the premium share and the largest sources of premium usage outside
   the policy's expected places, with amounts from the report. Usage in a session listed under
   `[[policy.requested]]` was asked for: report it apart and never call it a deviation. A large
   premium session that is not listed may still have been asked for: say that it is not listed,
   not that nobody asked. Link the report.

## Rules

- The amounts are US dollars at API list prices, as Claude Code computes them. Never present a
  share of them as a percentage of a plan's usage limit; only the plan's usage page shows that.
- Name what the data does not cover (the report lists it), and do not fill the gaps with
  estimates presented as measurements.
- The report holds session ids and service names. Treat it as private to the user.
- Do not change a query to make a step pass. If the plan does not fit a question, say so.
