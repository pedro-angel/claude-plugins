---
name: usage-audit
description: Use when asked to audit Claude subscription or Claude Code usage (what it bought, why it cost that much, who chose each model, what to change), to check how much premium-model (Fable, Mythos) usage there is, or to repeat an earlier usage audit; needs Claude Code metrics in Honeycomb and Honeycomb's MCP server.
---

# Usage audit

An audit answers four questions, in this order: what did the usage buy, why did it cost that much,
what was avoidable, and what changes (who does it, what it saves, how the next audit sees it). A
table of usage by model answers none of them. It is the input.

Two kinds of work, kept apart:

- **The figures** come from `scripts/usage_audit.py`, which plans fixed queries, downloads their
  results itself and computes the report. The same data gives the same report every time.
- **The judgement** is yours: what each piece of work was for, what came out, causes, changes.

## What you need

- Claude Code exporting OpenTelemetry metrics and events to Honeycomb (`claude_code.cost.usage`,
  `claude_code.token.usage`, `claude_code.api_request`).
- Honeycomb's MCP server, with its `run_query` tool, and Python 3.11 or later.
- A config file, made from `config.example.toml`. Keep it and every report outside this plugin:
  they name your environments, sessions and work.

`S` below is this plugin's `scripts` folder (`../../scripts` from this file); `W` is a working
folder of the user's choice.

## Part 1: scope, before any figure

1. **Choose the window.** Ask only if the request leaves it open. `since:<time>` counts from a
   moment, such as a manual usage reset (without an offset it is read in the config's timezone);
   when the user has reset their usage, that is the window to report. `week` is the current weekly
   window. `days:N` goes back at most 60 days.
2. **Write down the standards**: the user's rules for choosing models, and what counts as accepted
   work (a merged pull request, a release, a decision, a document the user kept).
3. **Look for what the data does not contain.** List every place Claude runs and check that each
   one sends its cost. The usual holes:
   - **Programs that start `claude -p` inside a session.** Claude Code does not pass `OTEL_*`
     variables to the processes it starts
     ([documentation](https://code.claude.com/docs/en/monitoring-usage)), so review scripts,
     experiments and hooks are invisible, and their model may be a default nobody chose.
   - **Other Honeycomb environments.** Every one belongs in the config.
   - **Chats and hosts that export nothing.**

   Recover missing cost from saved records: `claude -p --output-format json` prints
   `total_cost_usd` and `modelUsage`. Put it in `W/external.json` (below). Name what stays missing
   and estimate it apart from the measured total.

## Part 2: figures

4. **Plan.** `python3 S/usage_audit.py plan --config <config> --window <window> --out W/plan.json`.
   `--until <time>` ends the window earlier; it must be in the past.
5. **Run each query unchanged.** For every entry of `queries` in the plan, call `run_query` with
   that entry's `environment_slug`, its `dataset_slug` or `environment_wide_query`, and its
   `query_spec` exactly as written. The next steps refuse a result whose query differs.
6. **Record the links at once** in `W/urls.json`: `{"<query id>": "<query_result_json URL>"}`,
   from each result's metadata. They expire after about 15 minutes.
7. **Collect.** `python3 S/usage_audit.py collect --plan W/plan.json --urls W/urls.json --out W/results`.
   If it fails, read its one-line reason. For a time-range or expired-link failure, plan again and
   repeat steps 4 to 7. Never edit a result file.
8. **Report.** `python3 S/usage_audit.py report --plan W/plan.json --results W/results --config <config> [--notes W/sessions.json] [--external W/external.json] --out W/report.md --json W/report.json`.
   Run it once without notes to see the large items, then again with them.

The two files you write, both optional:

- `sessions.json`, what the telemetry cannot say. Key: `ccr.session.id` or `session.id`.
  `{"<id>": {"title": "what the work was", "work": "piece of work it belongs to", "chosen_by": "who chose the model", "asked": "yes | no | unknown", "how": "the record that shows it"}}`
  When helper agents ran on a model someone else chose, add `helpers_chosen_by`, `helpers_asked` and `helpers_how`.
- `external.json`, a list of usage from other records:
  `[{"what": "…", "usd": 1.5, "by_model": {"<model>": 1.5}, "source": "the record", "work": "…", "chosen_by": "…", "asked": "…"}]`.
  `what`, `usd`, `by_model` and `source` are required, and `by_model` must add up to `usd`.

## Part 3: analysis

9. **Group by piece of work**, not by session or model. Add what each piece caused: threads,
   helper agents, reviews and retries. Leave at most 5% unidentified.
10. **Say what came out** of each piece, and judge the spend against it: it fits, it was too high
    for the result, or it was wasted. Check the outcome in its source, such as the merged pull
    requests, and do not take it from a title.
11. **Say who chose each model**: the user, a session, a script, or nobody (a default). Read the
    record that started the work. Without a record, write "unknown". A session missing from
    `[[policy.requested]]` may still have been asked for.
12. **Find the drivers.** Split the cost into context written, context read again and output. Then
    test the usual causes: old sessions woken, long contexts, repeated reviews, retries,
    compaction, turns that ended with nothing, and instructions loaded but not used. Give each an
    amount, also when it turns out not to matter.
13. **Price each alternative** with the same tokens at the other price, or with a comparable case
    from the user's own records. Give a range when it is an estimate. Fewer tokens is not a saving
    until it is priced, and savings that overlap are not added.

## Part 4: the audit

14. **Write it for the person who pays**, apart from `report.md`. Conclusions first, then what each
    piece of work bought, who chose the premium model, the findings by effect, what was checked
    and is fine, the changes, and the decisions the reader has to take.
    - A finding has five parts: the standard, what was found, the cause, the effect and the change,
      and says how sure it is. Without a cause or a change it is not ready.
    - A change names who does it, what it saves and how the next audit checks it.
    - Say each limit of the data once. Say what every session was about: ids mean nothing later.
15. **Have it attacked.** Give the draft and `W` to the `usage-audit-reviewer` agent, without your
    reasoning. Fix or answer its serious points before the user reads the audit.
16. **Check the last audit**, when there is one: did each change happen, and did it save what was
    estimated?

## Rules

- Amounts are US dollars at API list prices. Never present them as a bill, or a share of them as a
  percentage of a plan's usage limit; only the plan's usage page shows that.
- Look for usage that buys nothing, not for reasons to do less good work.
- Mark what is inferred. Do not present an estimate as a measurement.
- The report and both files hold session ids and names of work. Treat them as private to the user.
- Turning on the logging of prompts or replies is the user's decision, never a step of an audit.
