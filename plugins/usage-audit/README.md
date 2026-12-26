# usage-audit

A repeatable audit of Claude Code usage by model, from Claude Code's own OpenTelemetry metrics in
[Honeycomb](https://www.honeycomb.io/). It answers: how much of the usage went to premium models
(Claude Fable, Claude Mythos), where it came from, and how much of it falls outside the places a
model policy expects it.

## Install

```
/plugin install usage-audit --marketplace pedro-angel/claude-plugins
```

## Parts

- `scripts/usage_audit.py`: the deterministic part, Python 3.11+, standard library only.
  - `plan` writes four fixed Honeycomb queries for a window, with absolute times.
  - `collect` downloads each query's result and refuses it unless Honeycomb ran exactly the
    planned query and no group was cut off.
  - `report` computes a Markdown report (and JSON) from the downloaded results.
- `skills/usage-audit`: the procedure a session follows, including running the queries through
  Honeycomb's MCP server.
- `agents/usage-auditor.md`: a helper agent that runs the skill and returns the report.
- `config.example.toml`: the settings (Honeycomb environment, weekly window, premium models,
  where premium usage is expected, and the sessions someone asked to run on a premium model).

## Why the queries go through the MCP server

Honeycomb's REST Query Data API is limited to its Enterprise plan. Honeycomb's MCP server runs
queries on every plan and returns a link to each result's JSON, which includes the query that
ran. The script downloads that JSON and compares the query with the plan, so a result cannot
silently come from a changed query.

## What the report measures

US dollars at API list prices, as Claude Code computes them (`claude_code.cost.usage`), and
tokens by type (`claude_code.token.usage`), split by `model`, `query_source`, `effort`,
`service.name` and session. It does not measure the percentage of a subscription's usage limits;
only the plan's usage page shows that. Usage outside Claude Code (claude.ai chat, the chat apps)
and hosts that do not export metrics are not in the data.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests use synthetic data only.
