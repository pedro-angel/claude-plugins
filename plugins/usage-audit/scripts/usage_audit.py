#!/usr/bin/env python3
"""Deterministic audit of Claude Code usage by model, from Claude Code's OpenTelemetry metrics
in Honeycomb.

Three steps, so that no number from the telemetry passes through a language model:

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
Claude Code on the web, `ccr.session.id`. One query reads its `api_request` events, which say
when a request found nothing in the cache. The report can add two files a person or a session
writes: notes on what each session was for, and usage recovered from other records. Plan usage
limits are not in that data: the report gives API-price shares, never a percentage of a plan limit.

Python 3.11 or later, standard library only. Exit status 0 on success, 1 with a one-line reason
on any failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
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
PLAN_VERSION = 3
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")


class AuditError(Exception):
    """A failure the user must see as one line."""


# ---------------------------------------------------------------- configuration


def load_config(path: Path) -> dict[str, Any]:
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AuditError(f"cannot read config {path}: {exc}") from exc
    for section, key in [
        ("honeycomb", "dataset"),
        ("window", "timezone"),
        ("window", "week_starts"),
        ("policy", "premium_model_prefixes"),
        ("policy", "expected"),
        ("policy", "short_run_usd"),
    ]:
        if key not in cfg.get(section, {}):
            raise AuditError(f"config {path}: missing [{section}] {key}")
    hc = cfg["honeycomb"]
    if ("environment" in hc) == ("environments" in hc):
        raise AuditError(f"config {path}: [honeycomb] needs either environment or environments")
    hc.setdefault("environments", [hc["environment"]] if "environment" in hc else [])
    envs = hc["environments"]
    if not isinstance(envs, list) or not envs or len(set(envs)) != len(envs) or not all(
            isinstance(e, str) and SLUG.fullmatch(e) for e in envs):
        raise AuditError("config: [honeycomb] environments must be a list of different environment slugs")
    if cfg["window"]["week_starts"].lower() not in WEEKDAYS:
        raise AuditError(f"config: [window] week_starts must be a weekday name, got {cfg['window']['week_starts']!r}")
    for prefix in cfg["policy"]["premium_model_prefixes"]:
        if not isinstance(prefix, str) or '"' in prefix or "\\" in prefix or not prefix:
            raise AuditError(f"config: bad premium model prefix {prefix!r}")
    for rule in cfg["policy"]["expected"]:
        if not set(rule) <= {"surface", "query_source"} or not rule:
            raise AuditError(f"config: an [[policy.expected]] rule may only set surface and query_source, got {rule}")
    large = cfg["policy"].setdefault("large_item_usd", DEFAULT_LARGE_ITEM_USD)
    if not isinstance(large, (int, float)) or large <= 0:
        raise AuditError(f"config: [policy] large_item_usd must be a positive number, got {large!r}")
    reload_tokens = cfg["policy"].setdefault("reload_tokens", DEFAULT_RELOAD_TOKENS)
    if not isinstance(reload_tokens, int) or reload_tokens <= 0:
        raise AuditError(f"config: [policy] reload_tokens must be a positive whole number, got {reload_tokens!r}")
    for model, price in cfg.setdefault("prices", {}).items():
        if not isinstance(price, dict) or set(price) != set(PRICE_KEYS) or not all(
                isinstance(v, (int, float)) and v >= 0 for v in price.values()):
            raise AuditError(f"config: [prices.\"{model}\"] needs exactly {', '.join(PRICE_KEYS)}, in USD per million tokens")
    latest = cfg["policy"].setdefault("latest_models", [])
    if not isinstance(latest, list) or not all(isinstance(m, str) and m for m in latest):
        raise AuditError("config: [policy] latest_models must be a list of model names")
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
TS = {"name": "ts", "expression": "EVENT_TIMESTAMP()"}
DEFAULT_LARGE_ITEM_USD = 5.0
DEFAULT_RELOAD_TOKENS = 130_000
PRICE_KEYS = ["input", "output", "cacheRead", "cacheCreation"]


EVENT_QUERIES = {"reloads"}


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
        # Every model: one row per session, role (query_source) and model, largest first. Rows
        # below the limit may be cut off; collect checks that none at or above the large-item
        # threshold was.
        "large_items": {
            "calculations": [{"op": "SUM", "column": COST, "name": "cost"},
                             {"op": "MIN", "column": "ts", "name": "first"},
                             {"op": "MAX", "column": "ts", "name": "last"}],
            "calculated_fields": [SURFACE, TS],
            "filters": [has_cost],
            "breakdowns": ["session.id", "ccr.session.id", "surface", "query_source", "model", "service.name"],
            "orders": [{"column": "cost", "order": "descending"}],
        },
        # Requests that had to write a large context again because its cache had expired: an old
        # session woken after a pause. New sessions start below the threshold, and requests after
        # a compaction carry another cache_outcome. From Claude Code's events, not its metrics.
        "reloads": {
            "calculations": [{"op": "COUNT", "name": "requests"},
                             {"op": "SUM", "column": "cost_usd", "name": "cost"},
                             {"op": "SUM", "column": "cache_creation_tokens", "name": "written"}],
            "filters": [{"column": "event.name", "op": "=", "value": "api_request"},
                        {"column": "cache_outcome", "op": "=", "value": "cold"},
                        {"column": "cache_creation_tokens", "op": ">=", "value": cfg["policy"]["reload_tokens"]}],
            "breakdowns": ["session.id", "ccr.session.id", "service.name", "model"],
        },
    }
    for spec in queries.values():
        spec.update({"from": frm, "to": to, "limit": 1000})
    entries = []
    for env in cfg["honeycomb"]["environments"]:
        for qid, spec in queries.items():
            scope = ({"environment_wide_query": True} if qid in EVENT_QUERIES
                     else {"dataset_slug": cfg["honeycomb"]["dataset"]})
            entries.append({"id": f"{qid}@{env}", "environment_slug": env, **scope, "query_spec": spec})
    return {
        "plan_version": PLAN_VERSION,
        "window": {"label": label, "from": start.isoformat().replace("+00:00", "Z"),
                   "to": end.isoformat().replace("+00:00", "Z")},
        "environments": cfg["honeycomb"]["environments"],
        "dataset_slug": cfg["honeycomb"]["dataset"],
        "large_item_usd": cfg["policy"]["large_item_usd"],
        "queries": entries,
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
            if qid.split("@")[0] != "large_items":
                raise AuditError(f"query {qid}: more groups than the limit of 1000; shorten the window")
            smallest = min(((r.get("data") or {}).get("cost") or 0.0 for r in result.get("results") or []), default=0.0)
            if smallest >= plan["large_item_usd"]:
                raise AuditError(f"query {qid}: groups at or above {plan['large_item_usd']} USD were cut off; "
                                 "shorten the window or raise large_item_usd")
        (out_dir / f"{qid}.json").write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- report


def rows(results_dir: Path, plan: dict[str, Any], qid: str) -> list[dict[str, Any]]:
    """The rows of one query, over every environment of the plan."""
    ids = [q["id"] for q in plan["queries"] if q["id"].split("@")[0] == qid]
    return [r["data"] for one in ids for r in read_json(results_dir / f"{one}.json").get("results") or []]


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


def older_versions(cost_rows: list[dict[str, Any]], latest: list[str]) -> list[dict[str, Any]]:
    """Cost by model, service and surface for every model that is not in `latest`."""
    if not latest:
        return []
    totals: dict[tuple, float] = defaultdict(float)
    for r in cost_rows:
        model = r.get("model") or "(none)"
        if model not in latest and (r.get("cost") or 0.0) > 0:
            totals[(model, r.get("service.name") or "(none)", r.get("surface") or "")] += r.get("cost") or 0.0
    return [{"model": m, "service": s, "surface": f, "cost": v}
            for (m, s, f), v in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]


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


ROLE = {"main": "main", "subagent": "helper agents", "auxiliary": "Claude Code's own calls"}
UNKNOWN = "unknown"
UNASSIGNED = "not assigned"


def utc(ts: Any) -> str:
    try:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return UNKNOWN


def annotation(notes: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """The session notes for a row, looked up by ccr.session.id, then session.id."""
    for key in (row.get("ccr.session.id"), row.get("session.id")):
        if key and key in notes:
            value = notes[key]
            return {"title": value} if isinstance(value, str) else dict(value)
    return {}


def large_items(results_dir: Path, plan: dict[str, Any], policy: dict[str, Any], notes: dict[str, Any]) -> list[dict[str, Any]]:
    """Each session, role and model at or above the large-item threshold, with what is known of it.

    Who chose the model and whether it was asked for come only from the session notes and the
    config's requested list; anything they do not state is "unknown".
    """
    requested = {e["session"]: e["reason"] for e in policy.get("requested", [])}
    items = []
    for r in rows(results_dir, plan, "large_items"):
        if (r.get("cost") or 0.0) < policy["large_item_usd"]:
            continue
        note = annotation(notes, r)
        role = r.get("query_source") or ""
        helper = role == "subagent"
        reason = requested.get(r.get("ccr.session.id") or "") or requested.get(r.get("session.id") or "")
        noted = note.get("helpers_asked" if helper else "asked")
        if reason and not helper:
            asked = f"yes: {reason}"
        elif noted:
            asked = noted
        elif is_premium(r.get("model") or "", policy["premium_model_prefixes"]) and expected(r, policy["expected"]):
            asked = "the policy expects it"
        else:
            asked = UNKNOWN
        items.append({
            "session": r.get("ccr.session.id") or r.get("session.id") or "",
            "title": note.get("title") or UNKNOWN,
            "surface": r.get("surface") or "",
            "service": r.get("service.name") or "",
            "role": ROLE.get(role, role or UNKNOWN),
            "model": r.get("model") or UNKNOWN,
            "cost": r.get("cost") or 0.0,
            "first": utc(r.get("first")),
            "last": utc(r.get("last")),
            "chosen_by": note.get("helpers_chosen_by" if helper else "chosen_by") or UNKNOWN,
            "asked": asked,
            "how": note.get("helpers_how" if helper else "how") or "",
        })
    items.sort(key=lambda i: (-i["cost"], i["session"], i["role"], i["model"]))
    return items


EXTERNAL_KEYS = {"what", "usd", "by_model", "source"}
EXTERNAL_OPTIONAL = {"work", "chosen_by", "asked"}


def check_external(entries: Any) -> list[dict[str, Any]]:
    """Usage recovered from other records than the telemetry, each with its source."""
    if not isinstance(entries, list):
        raise AuditError("external usage: expected a JSON list")
    for e in entries:
        if not isinstance(e, dict) or not EXTERNAL_KEYS <= set(e) <= EXTERNAL_KEYS | EXTERNAL_OPTIONAL:
            raise AuditError(f"external usage: an entry needs {', '.join(sorted(EXTERNAL_KEYS))} and may have "
                             f"{', '.join(sorted(EXTERNAL_OPTIONAL))}, got {e}")
        if not e["what"] or not e["source"]:
            raise AuditError(f"external usage: what and source may not be empty, got {e}")
        if abs(sum(e["by_model"].values()) - e["usd"]) > 0.05:
            raise AuditError(f"external usage {e['what']!r}: by_model does not add up to usd")
    return entries


def work_table(plan: dict[str, Any], results_dir: Path, notes: dict[str, Any], external: list[dict[str, Any]],
               prefixes: list[str]) -> list[dict[str, Any]]:
    """Cost by piece of work, from the session notes' `work` and the external entries' `work`."""
    work: dict[str, dict[str, Any]] = {}

    def add(name: str, model: str, cost: float, session: str) -> None:
        w = work.setdefault(name or UNASSIGNED, {"cost": 0.0, "premium": 0.0, "sessions": set()})
        w["cost"] += cost
        w["premium"] += cost if is_premium(model, prefixes) else 0.0
        if session:
            w["sessions"].add(session)

    for r in rows(results_dir, plan, "large_items"):
        if (r.get("cost") or 0.0) > 0:
            add(annotation(notes, r).get("work", ""), r.get("model") or "", r["cost"],
                r.get("ccr.session.id") or r.get("session.id") or "")
    for e in external:
        for model, cost in e["by_model"].items():
            add(e.get("work", ""), model, cost, "")
    return [{"work": k, "cost": v["cost"], "premium": v["premium"], "sessions": len(v["sessions"])}
            for k, v in sorted(work.items(), key=lambda kv: (kv[0] == UNASSIGNED, -kv[1]["cost"], kv[0]))]


def cost_split(tokens: dict[str, dict[str, float]], prices: dict[str, dict[str, float]]) -> list[dict[str, Any]]:
    """Each priced model's cost by token type, from the configured prices."""
    return [{"model": m, **{k: tokens[m].get(k, 0.0) * prices[m][k] / 1e6 for k in PRICE_KEYS}}
            for m in sorted(tokens) if m in prices]


def build_report(plan: dict[str, Any], results_dir: Path, cfg: dict[str, Any],
                 notes: dict[str, Any] | None = None,
                 external: list[dict[str, Any]] | None = None) -> tuple[str, dict[str, Any]]:
    policy = cfg["policy"]
    prefixes = policy["premium_model_prefixes"]
    notes = notes or {}
    external = external or []
    if plan.get("plan_version") != PLAN_VERSION:
        raise AuditError(f"plan version {plan.get('plan_version')} is not {PLAN_VERSION}; plan and collect again")
    titles = {k: (v if isinstance(v, str) else v.get("title", "")) for k, v in notes.items()}

    cost_rows = rows(results_dir, plan, "cost_by_dimension")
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
    for r in rows(results_dir, plan, "tokens_by_model"):
        tokens[r.get("model") or "(none)"][r.get("type") or "(none)"] += r.get("tokens") or 0.0

    days: dict[str, dict[str, float]] = defaultdict(lambda: {"premium": 0.0, "other": 0.0})
    for r in rows(results_dir, plan, "cost_by_day"):
        days[r.get("day") or "(none)"]["premium" if r.get("is_premium") else "other"] += r.get("cost") or 0.0

    sessions = classify(rows(results_dir, plan, "premium_sessions"), policy)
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

    items = large_items(results_dir, plan, policy, notes)
    older = older_versions(cost_rows, policy["latest_models"])
    ext_total = sum(e["usd"] for e in external)
    ext_premium = sum(v for e in external for m, v in e["by_model"].items() if is_premium(m, prefixes))
    work = work_table(plan, results_dir, notes, external, prefixes)
    reloads = sorted(({"session": r.get("ccr.session.id") or r.get("session.id") or "",
                       "title": annotation(notes, r).get("title") or UNKNOWN,
                       "service": r.get("service.name") or "", "model": r.get("model") or UNKNOWN,
                       "requests": int(r.get("requests") or 0), "written": int(r.get("written") or 0),
                       "cost": r.get("cost") or 0.0}
                      for r in rows(results_dir, plan, "reloads") if (r.get("requests") or 0) > 0),
                     key=lambda i: (-i["cost"], i["session"], i["model"]))
    split = cost_split(tokens, cfg.get("prices", {}))
    w = plan["window"]
    md = [f"# Claude usage audit: {w['label']}",
          "",
          f"Window: {w['from']} to {w['to']} (UTC). Source: Honeycomb environment"
          f"{'s' if len(plan['environments']) > 1 else ''} {', '.join(f'`{e}`' for e in plan['environments'])}, "
          f"dataset `{plan['dataset_slug']}`, metric `{COST}`"
          f"{'; and usage recovered from other records' if external else ''}.",
          "",
          "Amounts are US dollars at API list prices, as Claude Code computes them. They show where "
          "usage went, not how much of a plan's usage limit it used: plan limits are not in this data.",
          "",
          "## Summary",
          "",
          *([f"- **All usage found: {usd(total + ext_total)}. Premium models: {usd(premium_total + ext_premium)}, "
             f"{pct(premium_total + ext_premium, total + ext_total)}.** Of this, {usd(ext_total)} "
             f"({pct(ext_total, total + ext_total)}) is not in the telemetry. The lines below cover the telemetry only."]
            if external else []),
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
    if older:
        old_total = sum(o["cost"] for o in older)
        md.append(f"- Models that are not the latest version: {usd(old_total)}, {pct(old_total, total)} of the total "
                  f"({', '.join(sorted({o['model'] for o in older}))}).")
    if external:
        md += ["", "## Usage not in the telemetry", "",
               "Recovered from other records and added by hand. Each line names its record.", "",
               table(["What", "USD", "Models", "Model chosen by", "Asked for", "Record"],
                     [[e["what"], usd(e["usd"]), ", ".join(f"{m} {usd(v)}" for m, v in sorted(e["by_model"].items())),
                       e.get("chosen_by") or UNKNOWN, e.get("asked") or UNKNOWN, e["source"]]
                      for e in sorted(external, key=lambda e: (-e["usd"], e["what"]))])]
    if any(i["work"] != UNASSIGNED for i in work):
        whole = sum(i["cost"] for i in work)
        md += ["", "## By piece of work", "",
               "Which session belongs to which piece of work comes from the session notes of this run.", "",
               table(["Work", "USD", "Share", "Premium USD", "Sessions"],
                     [[i["work"], usd(i["cost"]), pct(i["cost"], whole), usd(i["premium"]), str(i["sessions"])]
                      for i in work])]
    md += ["", f"## Old sessions woken (contexts of {policy['reload_tokens']:,} tokens or more written again)", "",
           "A session that was idle longer than its cache lives writes its whole context again at the next message.", "",
           f"In total {sum(i['requests'] for i in reloads)} times, {usd(sum(i['cost'] for i in reloads))}.",
           *(["", table(["Session", "What the work was", "service.name", "Model", "Times", "Million tokens written", "USD"],
                        [[i["session"], i["title"], i["service"], i["model"], str(i["requests"]),
                          f"{i['written'] / 1e6:.2f}", usd(i["cost"])] for i in reloads[:15]])] if reloads else [])]
    if split:
        md += ["", "## What the money goes to", "", "Tokens of each type at the configured prices.", "",
               table(["Model", "New input", "Output", "Context read again", "Context written"],
                     [[i["model"], *(usd(i[k]) for k in PRICE_KEYS)] for i in split])]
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
           *(["", "## Older model versions", "",
              f"Usage of models other than the latest versions in the config ({', '.join(policy['latest_models'])}).", "",
              table(["Model", "service.name", "Surface", "USD"],
                    [[o["model"], o["service"], o["surface"], usd(o["cost"])] for o in older])
              if older else "None."] if policy["latest_models"] else []),
           "", f"## Large items (each session, role and model at or above {usd(policy['large_item_usd'])})", "",
           "What the work was, who chose the model and whether it was asked for come from the session notes "
           "of this run and the config's requested list, not from the telemetry; \"unknown\" means neither "
           "states it. Times are UTC, first and last data point.",
           "",
           table(["Session", "What the work was", "Surface", "service.name", "Role", "Model", "USD", "First", "Last",
                  "Model chosen by", "Asked for", "How known"],
                 [[i["session"], i["title"], i["surface"], i["service"], i["role"], i["model"], usd(i["cost"]),
                   i["first"], i["last"], i["chosen_by"], i["asked"], i["how"]] for i in items]),
           "", "## Largest premium sessions", "",
           table(["Session", "Title", "service.name", "Surface", "Effort", "USD", "Categories"],
                 [[sid[:8], titles.get(e["cloud_id"]) or titles.get(sid, ""), e["service"], e["surface"], e["effort"], usd(e["cost"]),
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
        "older_versions": [{**o, "cost": round(o["cost"], 2)} for o in older],
        "large_items": [{**i, "cost": round(i["cost"], 2)} for i in items],
        "external_usd": round(ext_total, 2),
        "external_premium_usd": round(ext_premium, 2),
        "all_usd": round(total + ext_total, 2),
        "all_premium_usd": round(premium_total + ext_premium, 2),
        "by_work": [{**i, "cost": round(i["cost"], 2), "premium": round(i["premium"], 2)} for i in work],
        "reloads": [{**i, "cost": round(i["cost"], 2)} for i in reloads],
        "cost_split_usd": [{"model": i["model"], **{k: round(i[k], 2) for k in PRICE_KEYS}} for i in split],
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
    r.add_argument("--notes", type=Path,
                   help='optional session notes: JSON object {"<ccr.session.id or session.id>": {"title", "chosen_by", '
                        '"asked", "how", "helpers_chosen_by", "helpers_asked", "helpers_how", "work"}} (all keys optional)')
    r.add_argument("--external", type=Path,
                   help='optional usage recovered from other records: JSON list of {"what", "usd", "by_model": {model: '
                        'USD}, "source"} with optional "work", "chosen_by", "asked"')
    r.add_argument("--titles", type=Path, help='older form of --notes: {"<ccr.session.id>": "<title>"}')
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
            notes = read_json(args.titles) if args.titles else {}
            if args.notes:
                notes.update(read_json(args.notes))
            md, data = build_report(read_json(args.plan), args.results, cfg, notes,
                                    check_external(read_json(args.external)) if args.external else [])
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
