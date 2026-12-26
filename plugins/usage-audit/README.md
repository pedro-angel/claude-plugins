# usage-audit

A repeatable audit of Claude Code usage. It answers what the usage bought, why it cost that much,
what was avoidable and what to change. Its figures come from Claude Code's own OpenTelemetry data in
[Honeycomb](https://www.honeycomb.io/).

## Install

```
/plugin install usage-audit --marketplace pedro-angel/claude-plugins
```

## Parts

- `skills/usage-audit`: the method, in four parts: scope, figures, analysis, and the audit itself.
- `scripts/usage_audit.py`: the deterministic part, Python 3.11+, standard library only.
  - `plan` writes six fixed Honeycomb queries per environment for a window, with absolute times.
  - `collect` downloads each query's result and refuses it unless Honeycomb ran exactly the
    planned query and no group was cut off.
  - `report` computes a Markdown report (and JSON) from the downloaded results.
- `agents/usage-auditor.md`: collects the figures, so that the query results stay out of the main
  session.
- `agents/usage-audit-reviewer.md`: reads the draft as the customer who pays for it, and checks its
  figures against the data. Read-only.
- `config.example.toml`: the settings (Honeycomb environments, weekly window, premium models and
  where they are expected, sessions someone asked to run on one, latest versions, prices).

## What is computed and what is judged

The script computes every figure in the report. A session cannot get these from the telemetry, so
it writes them in two optional files that the report reads:

- **Session notes**: what each session was for, which piece of work it belongs to, who chose the
  model, whether it was asked for, and the record that shows it.
- **External usage**: cost recovered from other records, each with its source. Claude Code does not
  pass its telemetry settings to the processes it starts
  ([documentation](https://code.claude.com/docs/en/monitoring-usage)), so a script that runs
  `claude -p` inside a session is missing from the telemetry.

Causes, outcomes and recommendations are the session's judgement, guided by the skill.

## Why the queries go through the MCP server

Honeycomb's REST Query Data API is limited to its Enterprise plan. Honeycomb's MCP server runs
queries on every plan and returns a link to each result's JSON, which includes the query that
ran. The script downloads that JSON and compares the query with the plan, so a result cannot
silently come from a changed query.

## What the amounts mean

US dollars at API list prices, as Claude Code computes them (`claude_code.cost.usage`). They compare
pieces of work with each other. They are not a bill, and not a percentage of a subscription's usage
limits; only the plan's usage page shows that. Usage outside Claude Code (claude.ai chat, the chat
apps) and hosts that export nothing are not in the data.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

The tests use synthetic data only.
