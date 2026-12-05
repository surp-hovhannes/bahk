"""Synthetic tests for the standalone G1 brief."""

import ast
import json
import math
import subprocess
import sys
import tempfile
import unittest
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from scripts.growth_brief import render_brief


def load_producer_definitions(module, names, namespace):
    """Run the pure producer definitions without importing Django or opening a database."""
    path = Path(__file__).resolve().parents[1] / f"{module}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    definitions = {}
    for node in tree.body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if name in names:
            definitions[name] = node
    if definitions.keys() != names:
        raise AssertionError(f"Missing producer definitions in {path.name}")
    exec(compile(ast.Module(body=list(definitions.values()), type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def producer_functions():
    functions = load_producer_definitions(
        "events/growth_cohorts",
        {"ACTIVATION", "RETENTION", "NESTED", "_cell", "_metric", "_suppress_numerator", "_suppress_nested"},
        {"math": math},
    )
    load_producer_definitions(
        "events/event_schema", {"NOTIFICATION_PROMPT_CHOICES", "NOTIFICATION_PROMPT_TRIGGERS"}, functions,
    )
    load_producer_definitions("notifications/utils", {"EXPO_ERROR_CODES"}, functions)
    return load_producer_definitions(
        "events/notification_funnel", {"_release", "_DisclosureGraph", "_protect_output", "_denominator"}, functions,
    )


def ratio(n, d, percent=None, interval=None, **extra):
    return {"numerator": n, "mature_denominator": d, "percent": percent, "wilson_95": interval, **extra}


def reports():
    end = "2026-12-04T00:00:00+00:00"
    growth = {
        "as_of": end, "signups_before": "2026-11-03T00:00:00+00:00",
        "activation_data_through": "2026-12-03T00:00:00+00:00",
        "data_freshness": "2026-12-03T20:00:00+00:00",
        "min_cell": 10, "granularity": "all", "cohort_timezone": "UTC", "caveats": [],
        "exclusions_sequential": {
            "staff": "<10", "superuser": "<10", "configured_ids": "<10", "configured_email_domains": "<10",
        },
        "cohorts": [{
            "cohort": "all_signups", "population": 1200, "timezone_fallback": ratio("<10", 1200),
            "first_action_within_7d": {"checklist_used": ratio("suppressed", "suppressed", immature=0)},
            "metrics": {
                "activation_24h": ratio(480, 1200, 40, [37.26, 42.8], immature=0),
                "d1": ratio("suppressed", 1200, immature=0),
                "d7": ratio("<10", 1200, immature=0),
            },
        }],
    }
    funnel = {
        "as_of": end, "since": "2026-11-04T00:00:00+00:00", "min_cell": 10, "data_freshness": None,
        "open_eligible_denominator": "not derivable", "caveats": [],
        "denominators": {
            "sends": "attempted tokens", "receipts_received": "accepted tickets with ticket_id",
            "receipt_outcomes": "matched receipts received", "destinations": "destination events in the group",
            "attribution": "distinct users with correlated opens",
            "prompt_selected": "users with preceding shown for this trigger",
            "prompt_os_result": "users with preceding selected enable for this trigger",
        },
        "groups": {"overall": {
            "attempted_tokens": {"count": "suppressed"},
            "provider_accepted": ratio("suppressed", "suppressed"),
            "matched_opens": {"count": 0},
            "open:tap": {"count": 0},
            "destination:prayer_set:opened": ratio("suppressed", "suppressed"),
            "associated_prayer_users": ratio(0, 0),
        }},
        "permission_prompts": {"first_fast_join:shown:None": {"count": 0}},
    }
    return growth, funnel


class GrowthBriefTests(unittest.TestCase):
    def test_formats_released_suppressed_zero_and_missing_cells(self):
        brief = render_brief(*reports())
        for line in (
            "| Meaningful activation within 24h | 480 | 1,200 | 0 | 40% |",
            "| Exact local-day D1 return | Suppressed | 1,200 | 0 | Unavailable |",
            "| Exact local-day D7 return | Suppressed | 1,200 | 0 | Unavailable |",
            "| Exact local-day D30 return | Unavailable | Unavailable | Unavailable | Unavailable |",
            "| Provider acceptance | Suppressed | Suppressed | attempted tokens | Unavailable |",
            "| Matched reported opens | 0 | — | open events (count) | — |",
            "| Unmatched reported opens | Unavailable | — | open events (count) | — |",
            "| First recorded prayer action within 30 min | 0 | 0 | "
            "distinct users with correlated opens | Unavailable |",
            "Latest recorded eligible lifecycle hour: Unavailable",
            "Latest global non-lifecycle analytics hour: 2026-12-03 20:00 UTC.",
            "This hour can include excluded accounts and does not establish cohort eligibility or data completeness.",
        ):
            self.assertIn(line, brief)
        self.assertNotIn("<10", brief)
        self.assertNotIn("0%", brief.replace("40%", ""))

    def test_accepts_partial_local_day_30_at_the_31_day_cutoff(self):
        growth, funnel = reports()
        metrics = growth["cohorts"][0]["metrics"]
        metrics["d30"] = ratio(236, 1180, 20, [17.82, 22.38], immature=20)
        metrics["return_days_8_30"] = ratio(354, 1180, 30, [27.45, 32.68], immature=20)
        brief = render_brief(growth, funnel)
        self.assertIn("| Exact local-day D30 return | 236 | 1,180 | 20 | 20% |", brief)
        self.assertIn("| Meaningful activation within 24h | 480 | 1,200 | 0 | 40% |", brief)
        self.assertIn("| Matched reported opens | 0 | — | open events (count) | — |", brief)

    def test_growth_producer_maturity_shapes_at_the_threshold(self):
        metric = producer_functions()["_metric"]
        for n, d, immature, expected in (
            (9, 1191, 9, "Suppressed | Suppressed | Suppressed | Unavailable"),
            (10, 1191, 9, "Suppressed | Suppressed | Suppressed | Unavailable"),
            (10, 1190, 10, "10 | 1,190 | 10 | 0.84%"),
            (0, 1200, 0, "Suppressed | 1,200 | 0 | Unavailable"),
            (9, 9, 1191, "Suppressed | Suppressed | Suppressed | Unavailable"),
            (9, 9, 9, "Suppressed | Suppressed | Suppressed | Unavailable"),
            (0, 0, 0, "Suppressed | Suppressed | Suppressed | Unavailable"),
            (10, 10, 0, "Suppressed | 10 | 0 | Unavailable"),
            (10, 19, 0, "Suppressed | 19 | 0 | Unavailable"),
            (10, 20, 0, "10 | 20 | 0 | 50%"),
        ):
            with self.subTest(n=n, d=d, immature=immature):
                growth, funnel = reports()
                cohort = growth["cohorts"][0]
                cohort["population"] = metric(d, d + immature, None, 10)["mature_denominator"]
                cohort["timezone_fallback"] = metric(0, d + immature, None, 10)
                cohort["metrics"] = {"d30": metric(n, d, immature, 10)}
                self.assertIn(f"| Exact local-day D30 return | {expected} |", render_brief(growth, funnel))

    def test_nested_windows_follow_producer_suppression(self):
        functions = producer_functions()
        metric = functions["_metric"]
        for smaller, larger in functions["NESTED"]:
            for difference, larger_denominator in ((0, 1200), (1, 1200), (9, 1200), (10, 1200), (1, 1190)):
                with self.subTest(pair=(smaller, larger), difference=difference, denominator=larger_denominator):
                    growth, funnel = reports()
                    # Supply every producer metric so its full pairwise pass runs.
                    metrics = {
                        name: metric(0, 1200, 0, 10)
                        for name in functions["ACTIVATION"] | functions["RETENTION"]
                    }
                    metrics[smaller] = metric(100, 1200, 0, 10)
                    metrics[larger] = metric(100 + difference, larger_denominator, 1200 - larger_denominator, 10)
                    growth["cohorts"][0]["metrics"] = metrics
                    if larger_denominator == 1200 and 0 < difference < 10:
                        with self.assertRaisesRegex(ValueError, "Unsafe released nested-window difference"):
                            render_brief(growth, funnel)
                    functions["_suppress_nested"](metrics, 10)
                    render_brief(growth, funnel)
                    del metrics[smaller]
                    render_brief(growth, funnel)

    def test_notification_producer_pair_suppression_and_structural_zeros(self):
        functions = producer_functions()
        for n, d, expected in (
            (0, 0, "0 | 0"),
            (0, 10, "0 | 10"),
            (10, 10, "10 | 10"),
            (9, 19, "Suppressed | Suppressed"),
            (10, 19, "Suppressed | Suppressed"),
            (10, 20, "10 | 20"),
        ):
            with self.subTest(n=n, d=d):
                growth, funnel = reports()
                cell = functions["_release"](n, d, 10)
                graph = functions["_DisclosureGraph"](10)
                numerator = graph.node("associated users", n)
                denominator = graph.node("open users", d)
                graph.subset(denominator, numerator, "complement")
                graph.bind(cell, "numerator", numerator)
                graph.bind(cell, "mature_denominator", denominator)
                graph.finish()
                funnel["groups"]["overall"]["associated_prayer_users"] = cell
                rate = "50%" if (n, d) == (10, 20) else "Unavailable"
                self.assertIn(
                    f"| First recorded prayer action within 30 min | {expected} | "
                    f"distinct users with correlated opens | {rate} |",
                    render_brief(growth, funnel),
                )

    def test_renders_notification_rates_against_their_own_denominators(self):
        growth, funnel = reports()
        growth["data_freshness"] = "2026-11-01T20:00:00+00:00"
        funnel["data_freshness"] = "2026-12-03T18:00:00+00:00"
        funnel["groups"]["overall"] = {
            "attempted_tokens": {"count": 200},
            "provider_accepted": ratio(150, 200, 75, [68, 81]),
            "accepted_tickets": ratio(120, 200, 60, [53, 67]),
            "receipts_received": ratio(80, 120, 66.67, [58, 75]),
            "receipt:ok": ratio(60, 80, 75, [64, 84]),
            "associated_prayer_users": ratio(20, 40, 50, [35, 65]),
        }
        brief = render_brief(growth, funnel)
        for line in (
            "Latest global non-lifecycle analytics hour: 2026-11-01 20:00 UTC.",
            "Latest recorded eligible lifecycle hour: 2026-12-03 18:00 UTC.",
            "This hour reflects eligible lifecycle activity within the notification window",
            "| Provider acceptance | 150 | 200 | attempted tokens | 75% |",
            "| Receipt coverage | 80 | 120 | accepted tickets with ticket ID | 66.67% |",
            "| Receipt OK | 60 | 80 | matched receipts received | 75% |",
            "| First recorded prayer action within 30 min | 20 | 40 | "
            "distinct users with correlated opens | 50% |",
            "action in the same action group can disqualify a user even if it predates the window.",
            "Opens in the final 30 minutes may have incomplete follow-up at the cutoff.",
        ):
            self.assertIn(line, brief)

    def test_prompt_open_and_destination_rows_preserve_producer_releases(self):
        growth, funnel = reports()
        functions = producer_functions()
        release = functions["_release"]
        graph = functions["_DisclosureGraph"](10)

        def protected(n, d, name, parent):
            cell = release(n, d, 10)
            graph.node(name, n)
            graph.node(parent, d)
            graph.subset(parent, name, (name, "complement"))
            graph.bind(cell, "numerator", name)
            graph.bind(cell, "mature_denominator", parent)
            return cell

        prompts = funnel["permission_prompts"]
        for trigger, granted in (("settings", 10), ("first_prayer", 19)):
            shown, enabled = (trigger, "shown"), (trigger, "enable")
            graph.node(shown, 40)
            prompts[f"{trigger}:shown:None"] = {"count": 40}
            graph.bind(prompts[f"{trigger}:shown:None"], "count", shown)
            prompts[f"{trigger}:selected:enable"] = protected(20, 40, enabled, shown)
            prompts[f"{trigger}:os_result:granted"] = protected(granted, 20, (trigger, "granted"), enabled)
            prompts[f"{trigger}:unmatched"] = {"count": 10}
        overall = funnel["groups"]["overall"]
        overall.update({
            "attempted_tokens": {"count": 60},
            "provider_accepted": protected(40, 60, "accepted", "attempts"),
            "accepted_tickets": protected(40, 60, "tickets", "attempts"),
            "receipts_received": protected(20, 40, "receipts", "tickets"),
            "receipt:ok": protected(10, 20, "ok", "receipts"),
            "matched_opens": {"count": 20},
            "unmatched_opens": {"count": 20},
            "open:tap": {"count": 20},
            "open:cold_start": {"count": 20},
            "destination:prayer_set:opened": protected(20, 40, "opened", "destinations"),
            "destination:fast:rejected": protected(20, 40, "rejected", "destinations"),
            "destination:none:opened": protected(0, 40, "none", "destinations"),
            "associated_prayer_users": protected(10, 20, "prayer", "correlated users"),
        })
        graph.finish()
        brief = render_brief(growth, funnel)
        for row in (
            "| Provider acceptance | 40 | 60 | attempted tokens | 66.67% |",
            "| Receipt OK | 10 | 20 | matched receipts received | 50% |",
            "| Reported opens via tap | 20 | — | open events (count) | — |",
            "| Reported opens via cold start | 20 | — | open events (count) | — |",
            "| Prayer set — opened | 20 | 40 | all recognized destination events overall | 50% |",
            "| No destination — opened | 0 | 40 | all recognized destination events overall | Unavailable |",
            "| Fast — unresolved | Unavailable | Unavailable | all recognized destination events overall |",
            "| First recorded prayer action within 30 min | 10 | 20 | distinct users with correlated opens | 50% |",
            "| Settings | Prompt shown | 40 | — | distinct users (count) | — |",
            "| Settings | Selected Enable | 20 | 40 | users with preceding shown for this trigger | 50% |",
            "| Settings | OS result granted | 10 | 20 | users with preceding Enable for this trigger | 50% |",
            "| Settings | Unmatched prompt stage | 10 | — | distinct users (count) | — |",
            "| First prayer | Prompt shown | Suppressed | — | distinct users (count) | — |",
            "| First prayer | OS result granted | Suppressed | Suppressed |",
            "| First fast join | Prompt shown | 0 | — | distinct users (count) | — |",
            "| First fast join | OS result granted | Unavailable | Unavailable |",
        ):
            self.assertIn(row, brief)

    def test_rejects_arbitrary_aggregate_labels_and_inconsistent_linked_cells(self):
        for section, key, cell, message in (
            ("prompts", "settings:os_result:private", ratio(10, 20), "Unexpected aggregate map"),
            ("overall", "destination:private:opened", ratio(10, 20), "Unexpected aggregate map"),
            ("overall", "send_error:private", ratio(10, 20), "Unexpected aggregate map"),
            ("overall", "open:private", {"count": 10}, "Unexpected aggregate map"),
            ("overall", "open:cold_start", {"count": "suppressed"}, "Inconsistent open coverage suppression"),
            ("overall", "destination:fast:rejected", ratio(10, 20), "Inconsistent notification denominator"),
            ("prompts", "first_fast_join:selected:enable", ratio(10, 20), "Inconsistent prompt denominator"),
            ("prompts", "first_fast_join:selected:enable", ratio("suppressed", "suppressed"),
             "Inconsistent prompt denominator"),
        ):
            with self.subTest(key=key, cell=cell):
                growth, funnel = reports()
                rows = funnel["permission_prompts"] if section == "prompts" else funnel["groups"]["overall"]
                rows[key] = cell
                with self.assertRaisesRegex(ValueError, message):
                    render_brief(growth, funnel)

    def test_rejects_visible_small_matched_open_session_complement(self):
        growth, funnel = reports()
        funnel["groups"]["overall"].update({
            "matched_opens": {"count": 20},
            "opens_missing_session": {"count": 19},
        })
        with self.assertRaisesRegex(ValueError, "Unsafe matched-open session complement"):
            render_brief(growth, funnel)

    def test_rejects_incompatible_boundaries_and_thresholds(self):
        for index, key, value in (
            (0, "granularity", "week"),
            (0, "signups_before", None),
            (0, "signups_before", "2026-11-04T00:00:00+00:00"),
            (0, "activation_data_through", "2026-12-02T00:00:00+00:00"),
            (0, "data_freshness", "2026-12-03T20:14:00+00:00"),
            (1, "as_of", "2026-12-05T00:00:00+00:00"),
            (1, "since", "2026-12-04T00:00:00+00:00"),
            (1, "since", "2025-10-29T00:00:00+00:00"),
            (1, "data_freshness", "2026-11-03T23:00:00+00:00"),
            (1, "min_cell", 20),
            (0, "min_cell", 9),
        ):
            with self.subTest(key=key, value=value):
                pair = reports()
                pair[index][key] = value
                with self.assertRaises(ValueError):
                    render_brief(*pair)

    def test_rejects_unsafe_cells_and_payloads(self):
        for bad_cell in (
            ratio(5, 1200, immature=0),
            ratio(1195, 1200, 99.58, [98, 100], immature=0),
            ratio(1195, 1200, immature=0),
            ratio(1200, 1200, immature=0),
            ratio("suppressed", 1200, 40, [38, 42], immature=0),
            ratio("suppressed", 1200, interval=[38, 42], immature=0),
            ratio(480, 1100, immature=0),
            ratio(480, 1200, immature=10),
            ratio(480, 1199, immature="suppressed"),
            ratio(480, "suppressed", immature="<10"),
            ratio("suppressed", "suppressed", immature="suppressed"),
            ratio("suppressed", "<10", immature=1195),
            ratio(480, 1200, immature=0, user_ids=[123]),
        ):
            with self.subTest(cell=bad_cell):
                growth, funnel = reports()
                growth["cohorts"][0]["metrics"]["activation_24h"] = bad_cell
                with self.assertRaises(ValueError):
                    render_brief(growth, funnel)

    def test_checks_complements_in_other_validated_summaries(self):
        for summary in ("timezone", "first action", "destination", "permission"):
            with self.subTest(summary=summary):
                growth, funnel = reports()
                cohort = growth["cohorts"][0]
                unsafe = ratio(19, 20)
                if summary == "timezone":
                    cohort["timezone_fallback"] = unsafe
                elif summary == "first action":
                    cohort["first_action_within_7d"]["checklist_used"] = dict(unsafe, immature=0)
                elif summary == "destination":
                    funnel["groups"]["overall"]["destination:prayer_set:opened"] = unsafe
                else:
                    funnel["permission_prompts"]["first_fast_join:selected:enable"] = unsafe
                with self.assertRaisesRegex(ValueError, "Unsafe released complement"):
                    render_brief(growth, funnel)

    def test_rejects_released_alias_of_suppressed_notification_count(self):
        growth, funnel = reports()
        funnel["groups"]["overall"]["provider_accepted"] = ratio(60, 100, 60, [50, 69])
        with self.assertRaisesRegex(ValueError, "Inconsistent notification denominator or suppression"):
            render_brief(growth, funnel)

    def test_rejects_unsafe_provider_and_receipt_relationships_without_stdout(self):
        codes = producer_functions()["EXPO_ERROR_CODES"] | {"other"}
        send_categories = {f"send_error:{code}": (0, 100) for code in codes}
        send_categories["send_error:other"] = (40, 100)
        receipt_categories = {f"receipt_error:{code}": (0, 100) for code in codes}
        receipt_categories["receipt_error:other"] = (40, 100)
        for name, cells in (
            ("complete send categories expose a small missing outcome", {
                **send_categories, "provider_rejected": (39, 100),
            }),
            ("complete send categories disagree with complete outcomes", {
                **send_categories, "provider_rejected": (20, 100), "send_error": (30, 100),
            }),
            ("complete receipt categories disagree with receipt error", {
                **receipt_categories, "receipt:error": (50, 100),
            }),
            ("attempt partition", {"provider_accepted": (60, 100), "provider_rejected": (20, 100),
                                   "send_error": (19, 100)}),
            ("sparse attempt partition", {"provider_rejected": (20, 100), "send_error": (20, 100),
                                          "accepted_tickets": (59, 100)}),
            ("sparse receipt denominator", {"provider_rejected": (20, 100), "send_error": (20, 100),
                                             "receipt:ok": (20, 59)}),
            ("sparse receipt denominator exceeds attempts", {
                "provider_rejected": (20, 100), "send_error": (20, 100), "receipt:ok": (20, 61),
            }),
            ("sparse error categories and receipt denominator", {
                "send_error:other": (40, 100), "receipt_error:other": (20, 59),
            }),
            ("sparse acceptance to receipt denominator", {
                "provider_accepted": (60, 100), "receipt:ok": (20, 59),
            }),
            ("sparse receipt error outcome", {"receipt:ok": (40, 100), "receipt_error:other": (59, 100)}),
            ("sparse receipt error outcome exceeds total", {
                "receipt:ok": (40, 100), "receipt_error:other": (61, 100),
            }),
            ("ticket subset", {"provider_accepted": (60, 100), "accepted_tickets": (59, 100)}),
            ("more tickets than acceptances", {"provider_accepted": (60, 100), "accepted_tickets": (61, 100)}),
            ("send failure partition", {"provider_rejected": (20, 100), "send_error": (20, 100),
                                        "send_error:other": (39, 100)}),
            ("receipt partition", {"receipt:ok": (60, 100), "receipt:error": (39, 100)}),
            ("receipt error partition", {"receipt:error": (60, 100), "receipt_error:other": (59, 100)}),
            ("linked suppression", {"accepted_tickets": ("suppressed", "suppressed"),
                                    "receipt:ok": (20, 40)}),
            ("decreasing activation", {}),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                growth, funnel = reports()
                overall = funnel["groups"]["overall"]
                overall.pop("attempted_tokens")
                overall.pop("provider_accepted")
                overall.update({key: ratio(*value) for key, value in cells.items()})
                if name == "decreasing activation":
                    growth["cohorts"][0]["metrics"]["activation_7d"] = ratio(460, 1200, immature=0)
                growth_path = Path(directory) / "growth.json"
                funnel_path = Path(directory) / "funnel.json"
                growth_path.write_text(json.dumps(growth), encoding="utf-8")
                funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("growth_brief.py")), str(growth_path), str(funnel_path)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")

    def test_accepts_actual_provider_partition_releases(self):
        functions = producer_functions()
        for legacy_attempts in (0, 1, 10):
            with self.subTest(legacy_attempts=legacy_attempts):
                growth, funnel = reports()
                outcome_ranges = {
                    "attempted_tokens": range(100 + legacy_attempts),
                    "provider_accepted": range(60),
                    "provider_rejected": range(60, 80),
                    "send_error": range(80, 100),
                    "send_error:other": range(60, 100),
                    "accepted_tickets": range(60),
                    "receipts_received": range(40),
                    "receipt:ok": range(20),
                    "receipt:error": range(20, 40),
                    "receipt_error:other": range(20, 40),
                }
                for code in functions["EXPO_ERROR_CODES"]:
                    outcome_ranges[f"send_error:{code}"] = range(0)
                    outcome_ranges[f"receipt_error:{code}"] = range(0)
                counters = defaultdict(Counter)
                contributors = defaultdict(set)
                for kind in ("overall", "admin_manual"):
                    for key, members in outcome_ranges.items():
                        counters[kind][key] = len(members)
                        contributors[kind, key] = {(uid, uid) for uid in members}
                groups = {
                    kind: {
                        key: {"count": counts[key]} if key == "attempted_tokens" else
                        functions["_release"](counts[key], counts[functions["_denominator"](key)], 10)
                        for key in outcome_ranges
                    }
                    for kind, counts in counters.items()
                }
                for metrics in groups.values():
                    for action in ("prayer", "fast_join"):
                        metrics[f"associated_{action}_users"] = functions["_release"](0, 0, 10)
                prompts = {key: {} for key in (
                    f"{trigger}:{stage}:{choice}"
                    for trigger in functions["NOTIFICATION_PROMPT_TRIGGERS"]
                    for stage, choices in functions["NOTIFICATION_PROMPT_CHOICES"].items()
                    for choice in choices
                )}
                prompts.update({f"{trigger}:unmatched": {} for trigger in functions["NOTIFICATION_PROMPT_TRIGGERS"]})
                # Seed the presence of the percent field as the producer does.
                for key, cell in prompts.items():
                    if ":selected:" in key or ":os_result:" in key:
                        cell.update(functions["_release"](0, 0, 10))
                functions["_protect_output"](
                    groups, prompts, counters, defaultdict(set), dict.fromkeys(groups, 0),
                    defaultdict(set), 10, contributors,
                )
                funnel.update(groups=groups, permission_prompts=prompts)
                expected = "Suppressed | Suppressed" if legacy_attempts == 1 else f"60 | {100 + legacy_attempts}"
                self.assertIn(f"| Provider acceptance | {expected} |", render_brief(growth, funnel))

                # Remove rows from the real release while leaving denominator
                # aliases in any remaining rows, just as in sparse inputs.
                removable = (
                    "provider_accepted", "accepted_tickets", "receipts_received", "receipt:error",
                    "receipt_error:other", "provider_rejected", "send_error", "send_error:other",
                )
                for size in range(1, len(removable) + 1):
                    for omitted in combinations(removable, size):
                        with self.subTest(omitted=omitted):
                            sparse = {key: cell for key, cell in groups["overall"].items() if key not in omitted}
                            brief = render_brief(growth, {**funnel, "groups": {**groups, "overall": sparse}})
                            if "provider_accepted" in omitted:
                                self.assertIn("| Provider acceptance | Unavailable | Unavailable |", brief)

    def test_cli_writes_complete_output_or_a_generic_error(self):
        script = Path(__file__).with_name("growth_brief.py")
        with tempfile.TemporaryDirectory() as directory:
            growth_path = Path(directory) / "growth.json"
            funnel_path = Path(directory) / "funnel.json"
            growth, funnel = reports()
            growth_path.write_text(json.dumps(growth), encoding="utf-8")
            funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
            command = [sys.executable, str(script), str(growth_path), str(funnel_path)]
            result = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, render_brief(growth, funnel))
            growth["cohorts"][0]["metrics"]["activation_7d"] = ratio(489, 1200, immature=0)
            growth_path.write_text(json.dumps(growth), encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "growth brief: Unsafe released nested-window difference\n")
            del growth["cohorts"][0]["metrics"]["activation_7d"]
            growth_path.write_text(json.dumps(growth), encoding="utf-8")
            funnel["groups"]["overall"]["associated_prayer_users"] = ratio(19, 20)
            funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "growth brief: Unsafe released complement\n")
            del funnel["groups"]["overall"]["associated_prayer_users"]
            funnel["permission_prompts"]["first_fast_join:selected:enable"] = ratio("suppressed", "suppressed")
            funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "growth brief: Inconsistent prompt denominator or suppression\n")
            del funnel["permission_prompts"]["first_fast_join:selected:enable"]
            overall = funnel["groups"]["overall"]
            overall.update({name: {"count": 20} for name in (
                "matched_opens", "unmatched_opens", "open:tap", "open:cold_start",
            )})
            for cold_starts, rejected in ((20, False), (10, False), (19, True), (21, True), (None, False)):
                with self.subTest(cold_starts=cold_starts):
                    if cold_starts is None:
                        del overall["open:cold_start"]
                    else:
                        overall["open:cold_start"] = {"count": cold_starts}
                    funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
                    result = subprocess.run(command, capture_output=True, text=True, check=False)
                    if rejected:
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(result.stderr, "growth brief: Unsafe open entry remainder\n")
                    else:
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, render_brief(growth, funnel))
            for total, rejected in ((40, False), (50, False), (41, True), (39, True)):
                with self.subTest(destination_total=total):
                    overall.update({
                        "destination:prayer_set:opened": ratio(20, total),
                        "destination:fast:rejected": ratio(20, total),
                    })
                    funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
                    result = subprocess.run(command, capture_output=True, text=True, check=False)
                    if rejected:
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(result.stderr, "growth brief: Unsafe destination remainder\n")
                    else:
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, render_brief(growth, funnel))
            overall = {"accepted_tickets": ratio(60, 100)}
            funnel["groups"]["overall"] = overall
            for receipts, rejected in ((60, False), (50, False), (59, True), (61, True)):
                with self.subTest(receipts_without_coverage_row=receipts):
                    overall["receipt:ok"] = ratio(receipts, receipts)
                    funnel_path.write_text(json.dumps(funnel), encoding="utf-8")
                    result = subprocess.run(command, capture_output=True, text=True, check=False)
                    if rejected:
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(result.stderr, "growth brief: Unsafe provider or receipt remainder\n")
                    else:
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, render_brief(growth, funnel))
            funnel_path.write_text('{"private-row": "secret", "private-row": 123}', encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "growth brief: Duplicate JSON field\n")


if __name__ == "__main__":
    unittest.main()
