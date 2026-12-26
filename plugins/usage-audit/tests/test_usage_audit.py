"""Tests for usage_audit.py. Standard library only: python3 -m unittest discover -s tests

All data here is synthetic: invented session ids, service names and amounts.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import usage_audit as ua  # noqa: E402

UTC = dt.timezone.utc

CONFIG = """
[honeycomb]
environment = "example-env"
dataset = "metrics"

[window]
timezone = "Europe/Berlin"
week_starts = "monday"
week_start_time = "00:00"

[policy]
premium_model_prefixes = ["claude-fable-", "claude-mythos-"]
short_run_usd = 2.0

[[policy.expected]]
surface = "local"
query_source = "main"
"""


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def config(tmp: Path) -> dict:
    return ua.load_config(write(tmp / "config.toml", CONFIG))


def template_for(spec: dict) -> dict:
    """What Honeycomb returns as `template` for a query run exactly as planned."""
    return {
        "breakdowns": list(spec["breakdowns"]),
        "calculations": [dict(c) for c in spec["calculations"]],
        "filters": [dict(f) for f in spec["filters"]],
        "derived": [{"virtualcolumn": d["name"], "expression": d["expression"], "ad_hoc": True}
                    for d in spec.get("calculated_fields", [])],
        "start_time": int(spec["from"]),
        "end_time": int(spec["to"]),
        "granularity": 900,
        "limit": spec["limit"],
    }


def result(spec: dict, data_rows: list[dict], other: float = 0.0) -> dict:
    return {
        "template": template_for(spec),
        "results": [{"data": r} for r in data_rows],
        "other_by_aggregate": {"data": {"cost": other}},
    }


class WindowTests(unittest.TestCase):
    def test_week_starts_monday_midnight_berlin_in_winter(self):
        now = dt.datetime(2026, 12, 26, 7, 24, tzinfo=UTC)  # a Saturday
        self.assertEqual(ua.week_start(now, "Europe/Berlin", "monday", "00:00"),
                         dt.datetime(2026, 12, 20, 23, 0, tzinfo=UTC))

    def test_one_minute_before_the_reset_belongs_to_the_previous_week(self):
        now = dt.datetime(2026, 12, 27, 22, 59, tzinfo=UTC)  # Sunday 23:59 Berlin
        self.assertEqual(ua.week_start(now, "Europe/Berlin", "monday", "00:00"),
                         dt.datetime(2026, 12, 20, 23, 0, tzinfo=UTC))

    def test_reset_time_later_on_the_same_weekday_means_the_window_began_a_week_earlier(self):
        now = dt.datetime(2026, 12, 21, 8, 0, tzinfo=UTC)  # Monday 09:00 Berlin
        self.assertEqual(ua.week_start(now, "Europe/Berlin", "monday", "10:00"),
                         dt.datetime(2026, 12, 14, 9, 0, tzinfo=UTC))

    def test_week_across_the_summer_time_change(self):
        now = dt.datetime(2027, 3, 31, 12, 0, tzinfo=UTC)  # after 28 Mar 2027, Berlin is UTC+2
        self.assertEqual(ua.week_start(now, "Europe/Berlin", "monday", "00:00"),
                         dt.datetime(2027, 3, 28, 22, 0, tzinfo=UTC))

    def test_since_without_offset_is_read_in_the_config_timezone(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(Path(d))
        start, label = ua.resolve_window(cfg, "since:2026-12-25T09:00", dt.datetime(2026, 12, 26, tzinfo=UTC))
        self.assertEqual(start, dt.datetime(2026, 12, 25, 8, 0, tzinfo=UTC))
        self.assertEqual(label, "since 2026-12-25T08:00:00Z")

    def test_since_with_offset_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(Path(d))
        start, _ = ua.resolve_window(cfg, "since:2026-12-25T08:00:00Z", dt.datetime(2026, 12, 26, tzinfo=UTC))
        self.assertEqual(start, dt.datetime(2026, 12, 25, 8, 0, tzinfo=UTC))

    def test_days_window_is_bounded_by_retention(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(Path(d))
        with self.assertRaises(ua.AuditError):
            ua.resolve_window(cfg, "days:61", dt.datetime(2026, 12, 26, tzinfo=UTC))


class ConfigTests(unittest.TestCase):
    def test_expected_rule_may_only_name_surface_and_query_source(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "c.toml", CONFIG + '\n[[policy.expected]]\nservice = "x"\n')
            with self.assertRaises(ua.AuditError):
                ua.load_config(path)

    def test_large_item_threshold_must_be_positive(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "c.toml", CONFIG.replace("short_run_usd = 2.0", "short_run_usd = 2.0\nlarge_item_usd = 0"))
            with self.assertRaises(ua.AuditError):
                ua.load_config(path)

    def test_requested_entry_needs_session_and_reason(self):
        with tempfile.TemporaryDirectory() as d:
            for extra in ['session = "s-1"\n', 'session = "s-1"\nreason = ""\n',
                          'session = "s-1"\nreason = "x"\nmodel = "y"\n']:
                path = write(Path(d) / "c.toml", CONFIG + "\n[[policy.requested]]\n" + extra)
                with self.assertRaises(ua.AuditError):
                    ua.load_config(path)
            path = write(Path(d) / "c.toml", CONFIG + '\n[[policy.requested]]\nsession = "s-1"\nreason = "x"\n')
            self.assertEqual(ua.load_config(path)["policy"]["requested"][0]["session"], "s-1")

    def test_prefix_with_a_quote_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "c.toml", CONFIG.replace('"claude-mythos-"', '"a\\"b"'))
            with self.assertRaises(ua.AuditError):
                ua.load_config(path)


class PlanTests(unittest.TestCase):
    def test_plan_has_fixed_queries_with_absolute_times(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(Path(d))
        start = dt.datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
        end = dt.datetime(2026, 12, 26, 7, 24, tzinfo=UTC)
        plan = ua.build_plan(cfg, start, end, "test")
        self.assertEqual([q["id"] for q in plan["queries"]],
                         [f"{q}@example-env" for q in ["cost_by_dimension", "tokens_by_model", "cost_by_day",
                                                        "premium_sessions", "large_items", "reloads"]])
        for q in plan["queries"]:
            self.assertEqual(q["query_spec"]["from"], str(int(start.timestamp())))
            self.assertEqual(q["query_spec"]["to"], str(int(end.timestamp())))
            self.assertEqual(q["query_spec"]["limit"], 1000)
        premium = plan["queries"][3]["query_spec"]["calculated_fields"][1]["expression"]
        self.assertEqual(premium, 'OR(STARTS_WITH($model, "claude-fable-"), STARTS_WITH($model, "claude-mythos-"))')

    def test_plan_repeats_every_query_for_every_environment(self):
        with tempfile.TemporaryDirectory() as d:
            text = CONFIG.replace('environment = "example-env"', 'environments = ["env-a", "env-b"]')
            cfg = ua.load_config(write(Path(d) / "c.toml", text))
        plan = ua.build_plan(cfg, dt.datetime(2026, 12, 25, tzinfo=UTC), dt.datetime(2026, 12, 26, tzinfo=UTC), "t")
        self.assertEqual(len(plan["queries"]), 12)
        by_env = {q["environment_slug"] for q in plan["queries"] if q["id"].startswith("cost_by_day@")}
        self.assertEqual(by_env, {"env-a", "env-b"})
        for q in plan["queries"]:
            events = q["id"].startswith("reloads@")
            self.assertEqual(q.get("environment_wide_query", False), events)
            self.assertEqual("dataset_slug" in q, not events)

    def test_config_needs_exactly_one_way_to_name_environments(self):
        with tempfile.TemporaryDirectory() as d:
            for line in ['', 'environment = "a"\nenvironments = ["a"]', 'environments = []',
                         'environments = ["a", "a"]', 'environments = ["../a"]']:
                path = write(Path(d) / "c.toml", CONFIG.replace('environment = "example-env"', line))
                with self.assertRaises(ua.AuditError):
                    ua.load_config(path)

    def test_a_price_needs_every_token_type(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(Path(d) / "c.toml", CONFIG + '\n[prices."claude-opus-5-6"]\noutput = 20\n')
            with self.assertRaisesRegex(ua.AuditError, "needs exactly"):
                ua.load_config(path)

    def test_plan_refuses_an_end_in_the_future(self):
        with tempfile.TemporaryDirectory() as d:
            write(Path(d) / "config.toml", CONFIG)
            future = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
            err = io.StringIO()
            with redirect_stderr(err):
                code = ua.main(["plan", "--config", f"{d}/config.toml", "--window", "week",
                                "--until", future, "--out", f"{d}/plan.json"])
        self.assertEqual(code, 1)
        self.assertIn("future", err.getvalue())


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        cfg = config(self.dir)
        self.plan = ua.build_plan(cfg, dt.datetime(2026, 12, 25, 8, tzinfo=UTC),
                                  dt.datetime(2026, 12, 26, 7, tzinfo=UTC), "test")
        self.specs = {q["id"]: q["query_spec"] for q in self.plan["queries"]}
        self.urls = {qid: f"https://example.honeycomb.io/query_results/{qid}" for qid in self.specs}

    def tearDown(self):
        self.tmp.cleanup()

    def fetcher(self, results: dict):
        return lambda url: results[url.rsplit("/", 1)[1]]

    def test_matching_results_are_saved(self):
        results = {qid: result(spec, []) for qid, spec in self.specs.items()}
        ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))
        self.assertEqual(sorted(p.name for p in (self.dir / "out").iterdir()),
                         sorted(f"{qid}.json" for qid in self.specs))

    def test_large_items_may_cut_off_only_small_rows(self):
        results = {qid: result(spec, []) for qid, spec in self.specs.items()}
        results["large_items@example-env"] = result(self.specs["large_items@example-env"], [{"cost": 9.0}, {"cost": 1.0}], other=3.0)
        ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))
        results["large_items@example-env"] = result(self.specs["large_items@example-env"], [{"cost": 9.0}, {"cost": 6.0}], other=3.0)
        with self.assertRaisesRegex(ua.AuditError, "cut off"):
            ua.collect(self.plan, self.urls, self.dir / "out2", fetch=self.fetcher(results))

    def test_other_queries_may_not_cut_off_rows(self):
        results = {qid: result(spec, []) for qid, spec in self.specs.items()}
        results["premium_sessions@example-env"] = result(self.specs["premium_sessions@example-env"], [{"cost": 1.0}], other=3.0)
        with self.assertRaisesRegex(ua.AuditError, "more groups"):
            ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))

    def test_a_different_time_range_is_refused(self):
        results = {qid: result(spec, []) for qid, spec in self.specs.items()}
        results["cost_by_day@example-env"]["template"]["end_time"] -= 60  # Honeycomb clamped the end
        with self.assertRaisesRegex(ua.AuditError, "time range"):
            ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))

    def test_a_different_filter_is_refused(self):
        results = {qid: result(spec, []) for qid, spec in self.specs.items()}
        results["premium_sessions@example-env"]["template"]["filters"].pop()
        with self.assertRaisesRegex(ua.AuditError, "filters"):
            ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))

    def test_truncated_results_are_refused(self):
        results = {qid: result(spec, [], other=1.5) for qid, spec in self.specs.items()}
        with self.assertRaisesRegex(ua.AuditError, "limit"):
            ua.collect(self.plan, self.urls, self.dir / "out", fetch=self.fetcher(results))

    def test_an_unplanned_url_is_refused_before_any_download(self):
        calls = []
        urls = dict(self.urls, extra="https://example.honeycomb.io/x")
        with self.assertRaisesRegex(ua.AuditError, "unplanned"):
            ua.collect(self.plan, urls, self.dir / "out", fetch=lambda u: calls.append(u))
        self.assertEqual(calls, [])

    def test_only_honeycomb_https_urls_are_downloaded(self):
        for url in ["http://example.honeycomb.io/x", "https://honeycomb.io.example.com/x", "file:///etc/passwd"]:
            with self.assertRaises(ua.AuditError):
                ua.fetch_json(url)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = config(self.dir)
        self.plan = ua.build_plan(self.cfg, dt.datetime(2026, 12, 25, 8, tzinfo=UTC),
                                  dt.datetime(2026, 12, 26, 7, tzinfo=UTC), "test")
        specs = {q["id"]: q["query_spec"] for q in self.plan["queries"]}
        fable, opus = "claude-fable-5-2", "claude-opus-5-6"
        data = {
            "cost_by_dimension": [
                {"model": fable, "surface": "local", "query_source": "main", "service.name": "svc-a", "cost": 30.0},
                {"model": fable, "surface": "cloud", "query_source": "main", "service.name": "svc-b", "cost": 60.0},
                {"model": fable, "surface": "cloud", "query_source": "subagent", "service.name": "svc-b", "cost": 5.0},
                {"model": fable, "surface": "cloud", "query_source": "main", "service.name": "svc-c", "cost": 5.0},
                {"model": opus, "surface": "cloud", "query_source": "main", "service.name": "svc-b", "cost": 290.0},
                {"model": opus, "surface": "cloud", "query_source": "subagent", "service.name": "svc-b", "cost": 10.0},
            ],
            "tokens_by_model": [{"model": fable, "type": "output", "tokens": 2_000_000}],
            "cost_by_day": [{"day": "2026-12-25", "is_premium": True, "cost": 100.0},
                            {"day": "2026-12-25", "is_premium": False, "cost": 300.0}],
            "premium_sessions": [
                {"session.id": "s-local-1", "surface": "local", "query_source": "main", "service.name": "svc-a",
                 "cost": 30.0},
                {"session.id": "s-long-1", "surface": "cloud", "query_source": "main", "service.name": "svc-b",
                 "ccr.session.id": "c-long-1", "cost": 60.0},
                {"session.id": "s-long-1", "surface": "cloud", "query_source": "subagent", "service.name": "svc-b",
                 "ccr.session.id": "c-long-1", "cost": 5.0},
                *[{"session.id": f"s-short-{i}", "surface": "cloud", "query_source": "main",
                   "service.name": "svc-c", "cost": 0.5} for i in range(10)],
            ],
            "large_items": [
                {"session.id": "s-long-1", "ccr.session.id": "c-long-1", "surface": "cloud", "query_source": "main",
                 "model": fable, "service.name": "svc-b", "cost": 60.0, "first": 1798192800, "last": 1798196400},
                {"session.id": "s-local-1", "surface": "local", "query_source": "main", "model": fable,
                 "service.name": "svc-a", "cost": 30.0, "first": 1798192800, "last": 1798192900},
                {"session.id": "s-long-1", "ccr.session.id": "c-long-1", "surface": "cloud",
                 "query_source": "subagent", "model": opus, "service.name": "svc-b", "cost": 10.0,
                 "first": 1798192800, "last": 1798192900},
                {"session.id": "s-small", "surface": "cloud", "query_source": "main", "model": opus,
                 "service.name": "svc-b", "cost": 4.0, "first": 1798192800, "last": 1798192900},
            ],
        }
        results = self.dir / "results"
        results.mkdir()
        data["reloads"] = [{"session.id": "s-long-1", "ccr.session.id": "c-long-1", "service.name": "svc-b",
                            "model": fable, "requests": 2, "cost": 9.0, "written": 500_000}]
        for name, rows in data.items():
            qid = f"{name}@example-env"
            (results / f"{qid}.json").write_text(json.dumps(result(specs[qid], rows)), encoding="utf-8")
        self.md, self.data = ua.build_report(self.plan, results, self.cfg, {"c-long-1": "Example thread"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_totals(self):
        self.assertEqual(self.data["total_usd"], 400.0)
        self.assertEqual(self.data["premium_usd"], 100.0)
        self.assertEqual(self.data["premium_outside_expected_usd"], 70.0)

    def test_categories(self):
        self.assertEqual(self.data["premium_by_category_usd"], {
            "expected": 30.0, "requested": 0.0, "helper agents": 5.0, "auxiliary calls": 0.0, "short runs": 5.0,
            "long sessions": 60.0})
        self.assertEqual(self.data["premium_sessions_by_category"]["short runs"], 10)

    def test_a_requested_session_is_counted_apart_except_its_helpers(self):
        cfg = dict(self.cfg, policy=dict(self.cfg["policy"],
                                         requested=[{"session": "c-long-1", "reason": "asked for it"}]))
        md, data = ua.build_report(self.plan, self.dir / "results", cfg, {})
        self.assertEqual(data["premium_by_category_usd"]["requested"], 60.0)
        self.assertEqual(data["premium_by_category_usd"]["helper agents"], 5.0)
        self.assertEqual(data["premium_by_category_usd"]["long sessions"], 0.0)
        self.assertEqual(data["premium_outside_expected_usd"], 10.0)
        self.assertIn("Premium usage the user asked for ([[policy.requested]]): 60.00 in 1 session, 60%", md)

    def test_large_items_say_unknown_unless_a_note_or_the_config_says(self):
        items = {(i["session"], i["role"]): i for i in self.data["large_items"]}
        self.assertEqual(sorted(items), [("c-long-1", "helper agents"), ("c-long-1", "main"), ("s-local-1", "main")])
        self.assertEqual(items[("c-long-1", "main")]["title"], "Example thread")
        self.assertEqual(items[("c-long-1", "main")]["chosen_by"], "unknown")
        self.assertEqual(items[("c-long-1", "main")]["asked"], "unknown")
        self.assertEqual(items[("s-local-1", "main")]["asked"], "the policy expects it")
        self.assertEqual(items[("c-long-1", "main")]["first"], "12-25 10:00")

    def test_notes_and_requested_fill_the_large_items(self):
        cfg = dict(self.cfg, policy=dict(self.cfg["policy"],
                                         requested=[{"session": "c-long-1", "reason": "asked in the first message"}]))
        notes = {"c-long-1": {"title": "Example thread", "chosen_by": "the session that started it",
                              "how": "start call", "helpers_chosen_by": "the session itself",
                              "helpers_asked": "no", "helpers_how": "launch call names the model"}}
        md, data = ua.build_report(self.plan, self.dir / "results", cfg, notes)
        items = {(i["session"], i["role"]): i for i in data["large_items"]}
        self.assertEqual(items[("c-long-1", "main")]["asked"], "yes: asked in the first message")
        self.assertEqual(items[("c-long-1", "main")]["chosen_by"], "the session that started it")
        self.assertEqual(items[("c-long-1", "helper agents")]["chosen_by"], "the session itself")
        self.assertEqual(items[("c-long-1", "helper agents")]["asked"], "no")
        self.assertIn("| c-long-1 | Example thread | cloud | svc-b | main | claude-fable-5-2 | 60.00 |", md)

    def test_older_model_versions_are_flagged_only_when_the_config_names_the_latest(self):
        self.assertEqual(self.data["older_versions"], [])
        self.assertNotIn("Older model versions", self.md)
        cfg = dict(self.cfg, policy=dict(self.cfg["policy"], latest_models=["claude-fable-5-2"]))
        md, data = ua.build_report(self.plan, self.dir / "results", cfg, {})
        self.assertEqual(data["older_versions"], [
            {"model": "claude-opus-5-6", "service": "svc-b", "surface": "cloud", "cost": 300.0}])
        self.assertIn("Models that are not the latest version: 300.00, 75% of the total (claude-opus-5-6).", md)

    def test_titles_and_wording(self):
        self.assertIn("Example thread", self.md)
        self.assertIn("not how much of a plan's usage limit it used", self.md)
        self.assertIn("| claude-fable-5-2 | 100.00 | 25% | 5.00 |", self.md)

    def test_old_sessions_woken_are_listed(self):
        self.assertIn("In total 2 times, 9.00.", self.md)
        self.assertIn("| c-long-1 | Example thread | svc-b | claude-fable-5-2 | 2 | 0.50 | 9.00 |", self.md)

    def test_usage_from_other_records_is_added_and_kept_apart(self):
        external = ua.check_external([{"what": "Review runs", "usd": 100.0, "by_model": {"claude-fable-5-2": 100.0},
                                       "source": "their saved results", "work": "Reviews", "chosen_by": "nobody"}])
        md, data = ua.build_report(self.plan, self.dir / "results", self.cfg,
                                   {"c-long-1": {"title": "Example thread", "work": "Build"}}, external)
        self.assertEqual((data["total_usd"], data["all_usd"], data["all_premium_usd"]), (400.0, 500.0, 200.0))
        self.assertIn("**All usage found: 500.00. Premium models: 200.00, 40%.** Of this, 100.00 (20%)", md)
        self.assertIn("| Review runs | 100.00 | claude-fable-5-2 100.00 | nobody | unknown | their saved results |", md)
        self.assertEqual([(w["work"], w["cost"], w["premium"], w["sessions"]) for w in data["by_work"]],
                         [("Reviews", 100.0, 100.0, 0), ("Build", 70.0, 60.0, 1), ("not assigned", 34.0, 30.0, 2)])

    def test_external_usage_needs_a_source_and_must_add_up(self):
        good = {"what": "x", "usd": 1.0, "by_model": {"m": 1.0}, "source": "record"}
        ua.check_external([good])
        for bad in [{**good, "source": ""}, {**good, "usd": 2.0}, {**good, "extra": 1}, {"what": "x"}]:
            with self.assertRaises(ua.AuditError):
                ua.check_external([bad])

    def test_cost_split_uses_the_configured_prices(self):
        self.assertNotIn("What the money goes to", self.md)
        cfg = dict(self.cfg, prices={"claude-fable-5-2": {"input": 8, "output": 40, "cacheRead": 0.2, "cacheCreation": 16}})
        md, data = ua.build_report(self.plan, self.dir / "results", cfg, {})
        self.assertEqual(data["cost_split_usd"][0]["output"], 80.0)
        self.assertIn("| claude-fable-5-2 | 0.00 | 80.00 | 0.00 | 0.00 |", md)

    def test_a_plan_of_an_older_version_is_refused(self):
        with self.assertRaisesRegex(ua.AuditError, "plan version"):
            ua.build_report({**self.plan, "plan_version": 2}, self.dir / "results", self.cfg)

    def test_the_same_input_gives_the_same_report(self):
        md, data = ua.build_report(self.plan, self.dir / "results", self.cfg, {"c-long-1": "Example thread"})
        self.assertEqual((md, data), (self.md, self.data))

    def test_cli_report_writes_markdown_and_json(self):
        (self.dir / "plan.json").write_text(json.dumps(self.plan), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            code = ua.main(["report", "--plan", str(self.dir / "plan.json"), "--results", str(self.dir / "results"),
                            "--config", str(self.dir / "config.toml"), "--out", str(self.dir / "r.md"),
                            "--json", str(self.dir / "r.json")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.dir / "r.json").read_text())["total_usd"], 400.0)


if __name__ == "__main__":
    unittest.main()
