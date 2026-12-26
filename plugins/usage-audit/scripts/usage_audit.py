#!/usr/bin/env python3
"""Deterministic audit of Claude Code usage by model, from Claude Code's OpenTelemetry metrics
in Honeycomb.

Three steps, so that no number in the report passes through a language model:

  plan     Write the fixed query specifications for a time window, with absolute times.
  collect  Download each query's result JSON from the URL Honeycomb returned for it, and check
           that the query Honeycomb ran is exactly the planned one.
  report   Compute the report from the downloaded results.

Between plan and collect, something that can reach Honeycomb's query tool (its MCP server's
run_query) runs each planned query unchanged and records the `query_result_json` URL it gets
back. Honeycomb's REST Query Data API would remove that step, but it is limited to Honeycomb's
Enterprise plan.

The input is Claude Code's own metrics: `claude_code.cost.usage` (US dollars at API list prices,
computed by Claude Code) and `claude_code.token.usage`, with the attributes `model`,
`query_source` (main, subagent, auxiliary), `effort`, `session.id`, `service.name` and, in
Claude Code on the web, `ccr.session.id`. Plan usage limits are not in that data: the report
gives API-price shares, never a percentage of a plan limit.

Python 3.11 or later, standard library only. Exit status 0 on success, 1 with a one-line reason
on any failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import tomllib
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

COST = "claude_code.cost.usage"
TOKENS = "claude_code.token.usage"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
RESULT_HOSTS = (".honeycomb.io",)
PLAN_VERSION = 1


class AuditError(Exception):
    """A failure the user must see as one line."""


# ---------------------------------------------------------------- configuration


def load_config(path: Path) -> dict[str, Any]:
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AuditError(f"cannot read config {path}: {exc}") from exc
    for section, key in [
        ("honeycomb", "environment"),
        ("honeycomb", "dataset"),
        ("window", "timezone"),
        ("window", "week_starts"),
        ("policy", "premium_model_prefixes"),
        ("policy", "expected"),
        ("policy", "short_run_usd"),
    ]:
        if key not in cfg.get(section, {}):
            raise AuditError(f"config {path}: missing [{section}] {key}")
    if cfg["window"]["week_starts"].lower() not in WEEKDAYS:
        raise AuditError(f"config: [window] week_starts must be a weekday name, got {cfg['window']['week_starts']!r}")
    for prefix in cfg["policy"]["premium_model_prefixes"]:
        if not isinstance(prefix, str) or '"' in prefix or "\\" in prefix or not prefix:
            raise AuditError(f"config: bad premium model prefix {prefix!r}")
    for rule in cfg["policy"]["expected"]:
        if not set(rule) <= {"surface", "query_source"} or not rule:
            raise AuditError(f"config: an [[policy.expected]] rule may only set surface and query_source, got {rule}")
    for entry in cfg["policy"].get("requested", []):
        if set(entry) != {"session", "reason"} or not all(isinstance(v, str) and v for v in entry.values()):
            raise AuditError(f"config: a [[policy.requested]] entry needs exactly a session and a reason, got {entry}")
    return cfg


# ---------------------------------------------------------------- windows


def parse_time(text: str) -> dt.datetime:
    try:
        value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AuditError(f"not an ISO 8601 time: {text!r}") from exc
    if value.tzinfo is None:
        raise AuditError(f"time needs a UTC offset or Z: {text!r}")
    return value.astimezone(dt.timezone.utc)


def week_start(now: dt.datetime, tz_name: str, weekday: str, at: str) -> dt.datetime:
    """Start of the weekly window that contains `now`, in UTC."""
    tz = ZoneInfo(tz_name)
    hour, minute = (int(part) for part in at.split(":"))
    local = now.astimezone(tz)
    days_back = (local.weekday() - WEEKDAYS.index(weekday.lower())) % 7
    start_date = (local - dt.timedelta(days=days_back)).date()
    start = dt.datetime(start_date.year, start_date.month, start_date.day, hour, minute, tzinfo=tz)
    if start > local:  # the reset time later on the same weekday: the window began a week earlier
        start_date -= dt.timedelta(days=7)
        start = dt.datetime(start_date.year, start_date.month, start_date.day, hour, minute, tzinfo=tz)
    return start.astimezone(dt.timezone.utc)


def resolve_window(cfg: dict[str, Any], window: str, until: dt.datetime) -> tuple[dt.datetime, str]:
    if window == "week":
        start = week_start(until, cfg["window"]["timezone"], cfg["window"]["week_starts"],
                           cfg["window"].get("week_start_time", "00:00"))
        return start, "current weekly window"
    if window.startswith("days:"):
        try:
            days = int(window.split(":", 1)[1])
        except ValueError as exc:
            raise AuditError(f"bad window {window!r}: days:N needs a whole number") from exc
        if not 1 <= days <= 60:
            raise AuditError("days:N must be between 1 and 60 (Honeycomb keeps 60 days)")
        return until - dt.timedelta(days=days), f"last {days} days"
    if window.startswith("since:"):
        # A manual usage reset is a moment the user knows in local time, so a time
        # without an offset is read in the configured timezone.
        text = window.split(":", 1)[1]
        try:
            naive = dt.datetime.fromisoformat(text)
        except ValueError as exc:
            raise AuditError(f"not an ISO 8601 time: {text!r}") from exc
        if naive.tzinfo is None:
            start = naive.replace(tzinfo=ZoneInfo(cfg["window"]["timezone"])).astimezone(dt.timezone.utc)
        else:
            start = parse_time(text)
        return start, "since " + start.isoformat().replace("+00:00", "Z")
    raise AuditError(f"unknown window {window!r}: use week, days:N or since:<ISO time>")


# ---------------------------------------------------------------- plan


def premium_expression(prefixes: list[str]) -> str:
    parts = [f'STARTS_WITH($model, "{p}")' for p in prefixes]
    return parts[0] if len(parts) == 1 else "OR(" + ", ".join(parts) + ")"


SURFACE = {"name": "surface", "expression": 'IF(EXISTS(MAYBE("ccr.session.id")), "cloud", "local")'}
DAY = {"name": "day", "expression": 'FORMAT_TIME("%Y-%m-%d", EVENT_TIMESTAMP())'}


def build_plan(cfg: dict[str, Any], start: dt.datetime, end: dt.datetime, label: str) -> dict[str, Any]:
    if start >= end:
        raise AuditError("window start is not before its end")
    frm, to = str(int(start.timestamp())), str(int(end.timestamp()))
    premium = {"name": "is_premium", "expression": premium_expression(cfg["policy"]["premium_model_prefixes"])}
    has_cost = {"column": COST, "op": "exists"}
    queries = {
        "cost_by_dimension": {
            "calculations": [{"op": "SUM", "column": COST, "name": "cost"},
                             {"op": "COUNT_DISTINCT", "column": "session.id", "name": "sessions"}],
            "calculated_fields": [SURFACE],
            "filters": [has_cost],
            "breakdowns": ["model", "surface", "query_source", "effort", "service.name"],
        },
        "tokens_by_model": {
            "calculations": [{"op": "SUM", "column": TOKENS, "name": "tokens"}],
            "filters": [{"column": TOKENS, "op": "exists"}],
            "breakdowns": ["model", "type"],
        },
        "cost_by_day": {
            "calculations": [{"op": "SUM", "column": COST, "name": "cost"}],
            "calculated_fields": [DAY, premium],
            "filters": [has_cost],
            "breakdowns": ["day", "is_premium"],
        },
        "premium_sessions": {
            "calculations": [{"op": "SUM", "column": COST, "name": "cost"}],
            "calculated_fields": [SURFACE, premium],
            "filters": [has_cost, {"column": "is_premium", "op": "=", "value": True}],
            "breakdowns": ["session.id", "surface", "query_source", "effort", "service.name", "ccr.session.id"],
        },
    }
    for spec in queries.values():
        spec.update({"from": frm, "to": to, "limit": 1000})
    return {
        "plan_version": PLAN_VERSION,
        "window": {"label": label, "from": start.isoformat().replace("+00:00", "Z"),
                   "to": end.isoformat().replace("+00:00", "Z")},
        "environment_slug": cfg["honeycomb"]["environment"],
        "dataset_slug": cfg["honeycomb"]["dataset"],
        "queries": [{"id": qid, "query_spec": spec} for qid, spec in queries.items()],
    }


# ---------------------------------------------------------------- collect


def check_template(qid: str, spec: dict[str, Any], template: dict[str, Any]) -> None:
    """Fail unless Honeycomb ran exactly the planned query."""
    def norm_filters(filters):
        return sorted((f["column"], f["op"], json.dumps(f.get("value"))) for f in filters or [])

    def norm_calcs(calcs):
        return sorted((c["op"], c.get("column") or "", c.get("name") or "") for c in calcs or [])

    def norm_derived(items, key_name, key_expr):
        return sorted((d[key_name], d[key_expr]) for d in items or [])

    problems = []
    if list(template.get("breakdowns") or []) != spec["breakdowns"]:
        problems.append("breakdowns")
    if norm_calcs(template.get("calculations")) != norm_calcs(spec["calculations"]):
        problems.append("calculations")
    if norm_filters(template.get("filters")) != norm_filters(spec["filters"]):
        problems.append("filters")
    if norm_derived(template.get("derived"), "virtualcolumn", "expression") != norm_derived(
            spec.get("calculated_fields"), "name", "expression"):
        problems.append("calculated fields")
    if (template.get("start_time"), template.get("end_time")) != (int(spec["from"]), int(spec["to"])):
        problems.append("time range")
    if template.get("limit") != spec["limit"]:
        problems.append("limit")
    if problems:
        raise AuditError(f"query {qid}: Honeycomb ran a different query than planned ({', '.join(problems)})")


def fetch_json(url: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(RESULT_HOSTS):
        raise AuditError(f"refusing to download from {parsed.hostname or url!r}: not a Honeycomb https URL")
    try:
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (host checked above)
            return json.load(response)
    except Exception as exc:  # network, HTTP or JSON error: one line
        raise AuditError(f"download failed for a {parsed.hostname} result URL: {exc}") from exc


def collect(plan: dict[str, Any], urls: dict[str, str], out_dir: Path, fetch=fetch_json) -> None:
    extra = sorted(set(urls) - {q["id"] for q in plan["queries"]})
    if extra:
        raise AuditError(f"result URLs for unplanned queries: {', '.join(extra)}")
    out_dir.mkdir(parents=True, exist_ok=True)
    for query in plan["queries"]:
        qid = query["id"]
        if qid not in urls:
            raise AuditError(f"no result URL for query {qid}")
        result = fetch(urls[qid])
        check_template(qid, query["query_spec"], result.get("template") or {})
        other = (result.get("other_by_aggregate") or {}).get("data") or {}
        if any(value for value in other.values()):
            raise AuditError(f"query {qid}: more groups than the limit of 1000; shorten the window")
        (out_dir / f"{qid}.json").write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- report


def rows(results_dir: Path, qid: str) -> list[dict[str, Any]]:
    path = results_dir / f"{qid}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError(f"cannot read {path}: {exc}") from exc
    return [r["data"] for r in data.get("results") or []]


def is_premium(model: str, prefixes: list[str]) -> bool:
    return any(model.startswith(p) for p in prefixes)


def expected(row: dict[str, Any], rules: list[dict[str, str]]) -> bool:
    return any(all(row.get(k) == v for k, v in rule.items()) for rule in rules)


CATEGORY_ORDER = ["expected", "requested", "helper agents", "auxiliary calls", "short runs", "long sessions"]
CATEGORY_TEXT = {
    "expected": "where the policy expects it",
    "requested": "sessions the user asked to run on a premium model ([[policy.requested]])",
    "helper agents": "helper agents (query_source subagent)",
    "auxiliary calls": "Claude Code's own small calls (query_source auxiliary)",
    "short runs": "short runs (session premium cost under the threshold)",
    "long sessions": "long sessions (session premium cost at or above the threshold)",
}


def requested_ids(policy: dict[str, Any]) -> set[str]:
    return {e["session"] for e in policy.get("requested", [])}


def classify(session_rows: list[dict[str, Any]], policy: dict[str, Any]) -> list[dict[str, Any]]:
    asked = requested_ids(policy)
    totals: dict[str, float] = defaultdict(float)
    for r in session_rows:
        totals[r.get("session.id") or ""] += r.get("cost") or 0.0
    out = []
    for r in session_rows:
        if expected(r, policy["expected"]):
            cat = "expected"
        elif (r.get("session.id") in asked or r.get("ccr.session.id") in asked) and r.get("query_source") != "subagent":
            cat = "requested"
        elif r.get("query_source") == "subagent":
            cat = "helper agents"
        elif r.get("query_source") == "auxiliary":
            cat = "auxiliary calls"
        elif totals[r.get("session.id") or ""] < policy["short_run_usd"]:
            cat = "short runs"
        else:
            cat = "long sessions"
        out.append({**r, "category": cat, "session_total": totals[r.get("session.id") or ""]})
    return out


def pct(part: float, whole: float) -> str:
    return f"{round(100 * part / whole)}%" if whole else "n/a"


def usd(value: float) -> str:
    return f"{value:,.2f}"


def table(header: list[str], body: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(cells) + " |" for cells in body]
    return "\n".join(lines)


def build_report(plan: dict[str, Any], results_dir: Path, cfg: dict[str, Any],
                 titles: dict[str, str] | None = None) -> tuple[str, dict[str, Any]]:
    policy = cfg["policy"]
    prefixes = policy["premium_model_prefixes"]
    titles = titles or {}

    cost_rows = rows(results_dir, "cost_by_dimension")
    total = sum(r.get("cost") or 0.0 for r in cost_rows)
    by_model: dict[str, float] = defaultdict(float)
    helpers: dict[str, float] = defaultdict(float)
    by_service_premium: dict[str, float] = defaultdict(float)
    for r in cost_rows:
        model = r.get("model") or "(none)"
        by_model[model] += r.get("cost") or 0.0
        if r.get("query_source") == "subagent":
            helpers[model] += r.get("cost") or 0.0
        if is_premium(model, prefixes):
            by_service_premium[r.get("service.name") or "(none)"] += r.get("cost") or 0.0
    premium_total = sum(v for m, v in by_model.items() if is_premium(m, prefixes))

    tokens: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in rows(results_dir, "tokens_by_model"):
        tokens[r.get("model") or "(none)"][r.get("type") or "(none)"] += r.get("tokens") or 0.0

    days: dict[str, dict[str, float]] = defaultdict(lambda: {"premium": 0.0, "other": 0.0})
    for r in rows(results_dir, "cost_by_day"):
        days[r.get("day") or "(none)"]["premium" if r.get("is_premium") else "other"] += r.get("cost") or 0.0

    sessions = classify(rows(results_dir, "premium_sessions"), policy)
    by_cat: dict[str, float] = defaultdict(float)
    cat_sessions: dict[str, set] = defaultdict(set)
    for s in sessions:
        by_cat[s["category"]] += s.get("cost") or 0.0
        cat_sessions[s["category"]].add(s.get("session.id"))
    movable = sum(v for c, v in by_cat.items() if c not in ("expected", "requested"))

    per_session: dict[str, dict[str, Any]] = {}
    for s in sessions:
        sid = s.get("session.id") or ""
        entry = per_session.setdefault(sid, {"cost": 0.0, "service": s.get("service.name") or "",
                                             "surface": s.get("surface") or "", "cloud_id": s.get("ccr.session.id") or "",
                                             "effort": s.get("effort") or "", "categories": set()})
        entry["cost"] += s.get("cost") or 0.0
        entry["categories"].add(s["category"])
    top = sorted(per_session.items(), key=lambda kv: (-kv[1]["cost"], kv[0]))[:15]

    w = plan["window"]
    md = [f"# Claude usage audit: {w['label']}",
          "",
          f"Window: {w['from']} to {w['to']} (UTC). Source: Honeycomb environment "
          f"`{plan['environment_slug']}`, dataset `{plan['dataset_slug']}`, metric `{COST}`.",
          "",
          "Amounts are US dollars at API list prices, as Claude Code computes them. They show where "
          "usage went, not how much of a plan's usage limit it used: plan limits are not in this data.",
          "",
          "## Summary",
          "",
          f"- All models: {usd(total)}. Premium models ({', '.join(prefixes)}): {usd(premium_total)}, "
          f"{pct(premium_total, total)} of the total.",
          ]
    if by_cat.get("requested"):
        n = len(cat_sessions["requested"])
        md.append(f"- Premium usage the user asked for ([[policy.requested]]): {usd(by_cat['requested'])} "
                  f"in {n} session{'' if n == 1 else 's'}, {pct(by_cat['requested'], premium_total)} of premium usage.")
    md.append(f"- Premium usage outside the places the policy expects and not asked for: {usd(movable)}, "
              f"{pct(movable, premium_total)} of premium usage.")
    for cat in CATEGORY_ORDER[2:]:
        if by_cat.get(cat):
            n = len(cat_sessions[cat])
            md.append(f"  - {CATEGORY_TEXT[cat]}: {usd(by_cat[cat])} in {n} session{'' if n == 1 else 's'}")
    md += ["", "## By model", "",
           table(["Model", "USD", "Share", "Helper agents USD"],
                 [[m, usd(v), pct(v, total), usd(helpers.get(m, 0.0))]
                  for m, v in sorted(by_model.items(), key=lambda kv: (-kv[1], kv[0])) if v or m != "(none)"]),
           "", "## Premium usage by category", "",
           table(["Category", "USD", "Share of premium", "Sessions"],
                 [[CATEGORY_TEXT[c], usd(by_cat.get(c, 0.0)), pct(by_cat.get(c, 0.0), premium_total),
                   str(len(cat_sessions.get(c, ())))] for c in CATEGORY_ORDER]),
           "", "## Premium usage by service", "",
           table(["service.name", "USD", "Share of premium"],
                 [[s, usd(v), pct(v, premium_total)]
                  for s, v in sorted(by_service_premium.items(), key=lambda kv: (-kv[1], kv[0]))]),
           "", "## Largest premium sessions", "",
           table(["Session", "Title", "service.name", "Surface", "Effort", "USD", "Categories"],
                 [[sid[:8], titles.get(e["cloud_id"], ""), e["service"], e["surface"], e["effort"], usd(e["cost"]),
                   ", ".join(c for c in CATEGORY_ORDER if c in e["categories"])] for sid, e in top]),
           "", "## By day (UTC)", "",
           table(["Day", "Premium USD", "Other USD", "Premium share"],
                 [[d, usd(v["premium"]), usd(v["other"]), pct(v["premium"], v["premium"] + v["other"])]
                  for d, v in sorted(days.items())]),
           "", "## Tokens by model (millions)", "",
           table(["Model", "input", "output", "cacheRead", "cacheCreation"],
                 [[m, *(f"{t.get(k, 0.0) / 1e6:,.1f}" for k in ["input", "output", "cacheRead", "cacheCreation"])]
                  for m, t in sorted(tokens.items())]),
           "", "## Not in this data", "",
           "- usage outside Claude Code (claude.ai chat, the mobile and desktop chat apps), and any Claude Code "
           "host that does not export metrics to this dataset;",
           "- the percentage of a plan's usage limits, which only the plan's usage page shows.",
           ""]
    data = {
        "window": w,
        "total_usd": round(total, 2),
        "premium_usd": round(premium_total, 2),
        "premium_outside_expected_usd": round(movable, 2),
        "by_model_usd": {m: round(v, 2) for m, v in sorted(by_model.items())},
        "helpers_by_model_usd": {m: round(v, 2) for m, v in sorted(helpers.items())},
        "premium_by_category_usd": {c: round(by_cat.get(c, 0.0), 2) for c in CATEGORY_ORDER},
        "premium_sessions_by_category": {c: len(cat_sessions.get(c, ())) for c in CATEGORY_ORDER},
        "premium_by_service_usd": {s: round(v, 2) for s, v in sorted(by_service_premium.items())},
    }
    return "\n".join(md), data


# ---------------------------------------------------------------- command line


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError(f"cannot read {path}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan", help="write the query plan for a window")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--window", default="week", help="week (default), days:N, or since:<ISO time> (no offset = the config timezone; use it after a manual usage reset)")
    p.add_argument("--until", help="end of the window, ISO time with offset (default: now)")
    p.add_argument("--out", type=Path, required=True)

    c = sub.add_parser("collect", help="download and check the results of a plan")
    c.add_argument("--plan", type=Path, required=True)
    c.add_argument("--urls", type=Path, required=True, help='JSON object {"<query id>": "<query_result_json URL>"}')
    c.add_argument("--out", type=Path, required=True, help="directory for the result files")

    r = sub.add_parser("report", help="compute the report from collected results")
    r.add_argument("--plan", type=Path, required=True)
    r.add_argument("--results", type=Path, required=True)
    r.add_argument("--config", type=Path, required=True)
    r.add_argument("--titles", type=Path, help='optional JSON object {"<ccr.session.id>": "<title>"}')
    r.add_argument("--out", type=Path, required=True, help="report in Markdown")
    r.add_argument("--json", type=Path, help="the same figures as JSON")

    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            cfg = load_config(args.config)
            now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
            until = parse_time(args.until) if args.until else now
            if until > now:
                # Honeycomb ends a query at the moment it runs, so a future end
                # could never match the plan.
                raise AuditError("--until is in the future; give a time that has passed")
            start, label = resolve_window(cfg, args.window, until)
            plan = build_plan(cfg, start, until, label)
            args.out.write_text(json.dumps(plan, indent=1), encoding="utf-8")
            print(f"plan: {len(plan['queries'])} queries, {plan['window']['from']} to {plan['window']['to']}")
        elif args.command == "collect":
            collect(read_json(args.plan), read_json(args.urls), args.out)
            print(f"collect: results checked and saved in {args.out}")
        else:
            cfg = load_config(args.config)
            titles = read_json(args.titles) if args.titles else None
            md, data = build_report(read_json(args.plan), args.results, cfg, titles)
            args.out.write_text(md, encoding="utf-8")
            if args.json:
                args.json.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
            print(f"report: {args.out}")
    except AuditError as exc:
        print(f"usage_audit: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
