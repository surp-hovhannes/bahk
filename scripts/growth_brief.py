"""Format two sanitized Growth Gate 1 reports without a Django runtime."""

import argparse
import json
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path

GROWTH_ROWS = {
    "activation_24h": "Meaningful activation within 24h",
    "activation_72h": "Meaningful activation within 72h",
    "activation_7d": "Meaningful activation within 7 days",
    "d1": "Exact local-day D1 return",
    "d7": "Exact local-day D7 return",
    "d30": "Exact local-day D30 return",
    "return_days_1_7": "Any return on local days 1–7",
    "return_days_8_30": "Any return on local days 8–30",
}
# Mirrors events.growth_cohorts.NESTED without importing the Django producer.
NESTED_GROWTH_WINDOWS = (
    ("activation_24h", "activation_72h"),
    ("activation_24h", "activation_7d"),
    ("activation_72h", "activation_7d"),
    ("d1", "return_days_1_7"),
    ("d7", "return_days_1_7"),
    ("d30", "return_days_8_30"),
)
# Fixed producer vocabulary. Keep in sync with events.event_schema and Expo error codes.
DESTINATIONS = {
    "fast": "Fast", "devotional": "Devotional", "prayer_set": "Prayer set",
    "prayer_request": "Prayer request", "prayer_requests": "Prayer requests",
    "learn": "Learn", "activity": "Activity", "prayer": "Prayer",
    "url": "URL", "none": "No destination", "other": "Other destination",
}
DESTINATION_RESULTS = ("opened", "unresolved", "rejected")
PROMPT_TRIGGERS = {
    "first_prayer": "First prayer", "first_fast_join": "First fast join",
    "settings": "Settings", "other": "Other trigger",
}
PROMPT_ROWS = {
    "shown:None": ("Prompt shown", "distinct users (count)", None),
    "selected:enable": ("Selected Enable", "users with preceding shown for this trigger", "shown:None"),
    "selected:not_now": ("Selected Not Now", "users with preceding shown for this trigger", "shown:None"),
    "os_result:granted": ("OS result granted", "users with preceding Enable for this trigger", "selected:enable"),
    "os_result:denied": ("OS result denied", "users with preceding Enable for this trigger", "selected:enable"),
    "os_result:undetermined": (
        "OS result undetermined", "users with preceding Enable for this trigger", "selected:enable",
    ),
    "unmatched": ("Unmatched prompt stage", "distinct users (count)", None),
}
ERROR_CODES = {
    "DeviceNotRegistered", "MessageTooBig", "MessageRateExceeded", "MismatchSenderId",
    "InvalidCredentials", "DeveloperError", "other",
}
NOTIFICATION_GROUPS = {
    "overall", "upcoming_fast", "ongoing_fast", "daily_fast", "culmination_feast",
    "weekly_prayer_requests", "prayer_request_notifications", "fast_milestone",
    "nudge_nonjoin", "nudge_inactive", "nudge_activity_feed", "nudge_prayer_acceptance",
    "admin_manual", "test", "unclassified", "other_kinds",
}
FIRST_ACTIONS = {
    "checklist_used", "prayer_set_viewed", "devotional_viewed", "user_joined_fast", "prayer_request_accepted",
}
NOTIFICATION_ROWS = {
    "attempted_tokens": ("Recorded send attempts", "message × token attempts (count)"),
    "provider_accepted": ("Provider acceptance", "attempted tokens"),
    "provider_rejected": ("Provider rejection", "attempted tokens"),
    "send_error": ("Send error", "attempted tokens"),
    "accepted_tickets": ("Accepted tickets with ID", "attempted tokens"),
    "receipts_received": ("Receipt coverage", "accepted tickets with ticket ID"),
    "receipt:ok": ("Receipt OK", "matched receipts received"),
    "receipt:error": ("Receipt error", "matched receipts received"),
    "matched_opens": ("Matched reported opens", "open events (count)"),
    "unmatched_opens": ("Unmatched reported opens", "open events (count)"),
    "open:tap": ("Reported opens via tap", "open events (count)"),
    "open:cold_start": ("Reported opens via cold start", "open events (count)"),
    "opens_missing_session": ("Matched opens missing session", "open events (count)"),
    "associated_prayer_users": ("First recorded prayer action within 30 min", "distinct users with correlated opens"),
    "associated_fast_join_users": ("First recorded fast join within 30 min", "distinct users with correlated opens"),
}
NOTIFICATION_COUNTS = {
    "attempted_tokens", "matched_opens", "unmatched_opens", "opens_missing_session", "open:tap", "open:cold_start",
}
DESTINATION_ROWS = {
    f"destination:{destination}:{result}": (f"{label} — {result}", "all recognized destination events overall")
    for destination, label in DESTINATIONS.items()
    for result in DESTINATION_RESULTS
}
PROMPT_KEYS = {f"{trigger}:{row}" for trigger in PROMPT_TRIGGERS for row in PROMPT_ROWS}
NOTIFICATION_KEYS = NOTIFICATION_ROWS.keys() | DESTINATION_ROWS.keys() | {
    f"{prefix}:{error}" for prefix in ("send_error", "receipt_error") for error in ERROR_CODES
}
GROWTH_FIELDS = {
    "as_of", "signups_before", "activation_data_through", "data_freshness", "min_cell",
    "granularity", "cohort_timezone", "exclusions_sequential", "caveats", "cohorts",
}
FUNNEL_FIELDS = {
    "as_of", "since", "min_cell", "data_freshness", "open_eligible_denominator",
    "denominators", "caveats", "groups", "permission_prompts",
}
RATE_FIELDS = {"numerator", "mature_denominator", "percent", "wilson_95"}
FUNNEL_DENOMINATORS = {
    "sends": "attempted tokens", "receipts_received": "accepted tickets with ticket_id",
    "receipt_outcomes": "matched receipts received", "destinations": "destination events in the group",
    "attribution": "distinct users with correlated opens",
    "prompt_selected": "users with preceding shown for this trigger",
    "prompt_os_result": "users with preceding selected enable for this trigger",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def object_with_fields(value, fields):
    require(isinstance(value, dict) and value.keys() == fields, "Unexpected report or cell fields")


def timestamp(value, *, midnight=False):
    require(isinstance(value, str), "Expected a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Expected a UTC timestamp") from None
    require(
        parsed.utcoffset() == timedelta(0) and parsed.minute == parsed.second == parsed.microsecond == 0
        and (not midnight or parsed.hour == 0),
        "Expected UTC midnight for a boundary or an hour-aligned UTC freshness timestamp",
    )
    return parsed


def freshness(value, end, start=None):
    if value is None:
        return "Unavailable (no recorded freshness)"
    latest = timestamp(value)
    require(latest < end and (start is None or latest >= start), "Freshness falls outside the report window")
    return latest.strftime("%Y-%m-%d %H:00 UTC")


def count(value, minimum, *, zero=False, growth=False):
    if type(value) is int:
        require(value >= minimum or (zero and value == 0), "Count falls below the disclosure threshold")
    else:
        hidden = {"suppressed", f"<{minimum}"} if growth else {"suppressed"}
        require(isinstance(value, str) and value in hidden, "Unexpected count or suppression marker")


def finite_percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def validate_cell(cell, minimum, *, growth=False, immature=False, count_only=False):
    if count_only:
        object_with_fields(cell, {"count"})
        count(cell["count"], minimum, zero=True)
        return

    object_with_fields(cell, RATE_FIELDS | ({"immature"} if immature else set()))
    n, d = cell["numerator"], cell["mature_denominator"]
    count(n, minimum, zero=not growth, growth=growth)
    count(d, minimum, zero=not growth, growth=growth)
    if immature:
        count(cell["immature"], minimum, zero=True, growth=True)

    percent, interval = cell["percent"], cell["wilson_95"]
    visible = type(n) is int and type(d) is int
    require(not visible or n <= d, "Numerator exceeds denominator")
    if visible:
        # The notification disclosure graph can restore structural zeros, including
        # a zero complement. Growth's _metric suppresses even a zero complement.
        complement = d - n
        require(complement >= minimum or (not growth and complement == 0), "Unsafe released complement")
    if not growth:
        require((type(n) is int) == (type(d) is int), "Notification ratio has partial suppression")
    if percent is None:
        require(interval is None, "An unavailable rate must not expose an interval")
        return
    require(
        visible and min(n, d - n) >= minimum
        and (not immature or type(cell["immature"]) is int)
        and finite_percent(percent) and percent == round(100 * (n / d), 2)
        and isinstance(interval, list) and len(interval) == 2
        and all(finite_percent(bound) for bound in interval) and interval[0] <= percent <= interval[1],
        "Unsafe or inconsistent released rate",
    )


def cell_map(value, allowed):
    require(
        isinstance(value, dict) and value.keys() <= allowed,
        "Unexpected aggregate map",
    )
    return value


def validate_metadata(report):
    require(
        isinstance(report["caveats"], list) and all(isinstance(item, str) for item in report["caveats"]),
        "Expected report caveats",
    )
    minimum = report["min_cell"]
    require(type(minimum) is int and minimum >= 10, "Minimum cell must be an integer of at least 10")
    return minimum


def validate_growth(report, end, minimum):
    require(
        report["granularity"] == "all" and report["cohort_timezone"] == "UTC",
        "Expected the all-signups UTC cohort",
    )
    cutoff = timestamp(report["signups_before"], midnight=True)
    require(end - cutoff >= timedelta(days=31), "Signup cutoff must be at least 31 days before as-of")
    require(
        end - timestamp(report["activation_data_through"], midnight=True) == timedelta(days=1),
        "Expected the 24-hour activation ingestion lag",
    )
    exclusions = report["exclusions_sequential"]
    object_with_fields(exclusions, {"staff", "superuser", "configured_ids", "configured_email_domains"})
    for value in exclusions.values():
        count(value, minimum, growth=True)

    cohorts = report["cohorts"]
    require(isinstance(cohorts, list) and len(cohorts) == 1, "Expected exactly one all-signups cohort")
    cohort = cohorts[0]
    object_with_fields(cohort, {"cohort", "population", "timezone_fallback", "metrics", "first_action_within_7d"})
    require(cohort["cohort"] == "all_signups", "Expected the all-signups cohort")
    count(cohort["population"], minimum, growth=True)
    validate_cell(cohort["timezone_fallback"], minimum, growth=True)
    metrics = cell_map(cohort["metrics"], GROWTH_ROWS.keys())
    for cell in metrics.values():
        validate_cell(cell, minimum, growth=True, immature=True)
        numerator, mature, immature = cell["numerator"], cell["mature_denominator"], cell["immature"]
        small = f"<{minimum}"
        if type(mature) is int:
            require(
                type(immature) is int and mature + immature == cohort["population"],
                "Maturity counts disagree with the cohort population or suppression",
            )
        elif mature == small:
            # A below-threshold mature population hides its immature complement,
            # unless the immature count was itself small and nonzero first.
            require(
                numerator == small and immature in {small, "suppressed"},
                "Hidden mature denominator has inconsistent suppression",
            )
        else:
            require(
                numerator in {small, "suppressed"} and immature == small,
                "Hidden mature denominator has inconsistent suppression",
            )
    for smaller, larger in NESTED_GROWTH_WINDOWS:
        if smaller not in metrics or larger not in metrics:
            continue
        first, second = metrics[smaller], metrics[larger]
        first_count, second_count = first["numerator"], second["numerator"]
        if (
            type(first_count) is int and type(second_count) is int
            and first["mature_denominator"] == second["mature_denominator"]
        ):
            # Maturity validation above requires a visible denominator for each visible numerator.
            difference = second_count - first_count
            require(difference == 0 or difference >= minimum, "Unsafe released nested-window difference")
    for cell in cell_map(cohort["first_action_within_7d"], FIRST_ACTIONS).values():
        validate_cell(cell, minimum, growth=True, immature=True)
    return cutoff, cohort


def validate_provider_disclosure(aliases, minimum):
    # Only exhaustive breakdowns can establish the exact parent total. Legacy
    # attempts may have no recognized outcome, and acceptance does not imply a ticket.
    exhaustive = {
        "receipts_received": (("receipt:ok", "receipt:error"),),
        "receipt:error": (tuple(f"receipt_error:{code}" for code in sorted(ERROR_CODES)),),
        "send_failures": (
            ("provider_rejected", "send_error"),
            tuple(f"send_error:{code}" for code in sorted(ERROR_CODES)),
        ),
    }
    partitions = {
        **exhaustive,
        "attempted_tokens": (("provider_accepted", "send_failures"),),
        "provider_accepted": (("accepted_tickets",),),
        "accepted_tickets": (("receipts_received",),),
    }
    linked = partitions.keys() | {
        metric for breakdowns in partitions.values() for parts in breakdowns for metric in parts
    }
    visibility = {aliases[name] == "suppressed" for name in linked & aliases.keys()}
    require(len(visibility) <= 1, "Inconsistent provider or receipt suppression")

    def visible_counts(name):
        # Expand through missing intermediates using only visible descendants.
        # These temporary sums are used solely to check the input.
        total = aliases.get(name)
        subtotals = set()
        for parts in partitions.get(name, ()):
            child_totals, child_subtotals = zip(*(visible_counts(part) for part in parts))
            subtotals.update(sum(counts) for counts in product(*child_subtotals))
            if parts in exhaustive.get(name, ()) and all(type(value) is int for value in child_totals):
                exact = sum(child_totals)
                require(type(total) is not int or total == exact, "Inconsistent exhaustive notification breakdown")
                total = exact
        if type(total) is int:
            require(
                all(total == subtotal or total - subtotal >= minimum for subtotal in subtotals),
                "Unsafe provider or receipt remainder",
            )
            subtotals.add(total)
        return total, subtotals or {0}

    visible_counts("attempted_tokens")


def validate_funnel_group(group, minimum):
    aliases = {}

    def bind(metric, value):
        require(aliases.setdefault(metric, value) == value, "Inconsistent notification denominator or suppression")

    for name, cell in cell_map(group, NOTIFICATION_KEYS).items():
        count_only = name in NOTIFICATION_COUNTS
        validate_cell(cell, minimum, count_only=count_only)
        if count_only:
            bind(name, cell["count"])
            continue

        bind(name, cell["numerator"])
        if name in {"provider_accepted", "provider_rejected", "send_error", "accepted_tickets"}:
            denominator = "attempted_tokens"
        elif name == "receipts_received":
            denominator = "accepted_tickets"
        elif name in {"receipt:ok", "receipt:error"} or name.startswith("receipt_error:"):
            denominator = "receipts_received"
        elif name.startswith("send_error:"):
            denominator = "attempted_tokens"
        elif name.startswith("destination:"):
            denominator = "destination_events"
        elif name in {"associated_prayer_users", "associated_fast_join_users"}:
            denominator = "open_users"
        else:
            raise ValueError("Unexpected notification metric")
        bind(denominator, cell["mature_denominator"])

    validate_provider_disclosure(aliases, minimum)

    destination_total = aliases.get("destination_events")
    if type(destination_total) is int:
        # Treat omitted rows as part of the remainder of the producer's partition.
        visible_destinations = sum(
            count for name, count in aliases.items()
            if name.startswith("destination:") and type(count) is int
        )
        remainder = destination_total - visible_destinations
        require(remainder == 0 or remainder >= minimum, "Unsafe destination remainder")

    # The producer links both open partitions and missing-session coverage.
    open_counts = {
        aliases[name] == "suppressed" for name in
        ("matched_opens", "unmatched_opens", "open:tap", "open:cold_start", "opens_missing_session")
        if name in aliases
    }
    require(len(open_counts) <= 1, "Inconsistent open coverage suppression")
    entry_partition = ("matched_opens", "unmatched_opens", "open:tap", "open:cold_start")
    if all(type(aliases.get(name)) is int for name in entry_partition):
        matched, unmatched, taps, cold_starts = (aliases[name] for name in entry_partition)
        # The producer protects the internal count of opens with unrecognized entries.
        remainder = matched + unmatched - taps - cold_starts
        require(remainder == 0 or remainder >= minimum, "Unsafe open entry remainder")
    if {"matched_opens", "opens_missing_session"} <= aliases.keys():
        matched, missing = aliases["matched_opens"], aliases["opens_missing_session"]
        if type(matched) is int:
            require(matched - missing == 0 or matched - missing >= minimum, "Unsafe matched-open session complement")


def validate_prompts(prompts, minimum):
    cell_map(prompts, PROMPT_KEYS)
    for trigger in PROMPT_TRIGGERS:
        aliases = {}
        for row, (_, _, parent) in PROMPT_ROWS.items():
            key = f"{trigger}:{row}"
            if key not in prompts:
                continue
            cell = prompts[key]
            validate_cell(cell, minimum, count_only=parent is None)
            value = cell["count"] if parent is None else cell["numerator"]
            require(aliases.setdefault(row, value) == value, "Inconsistent prompt denominator or suppression")
            if parent is not None:
                denominator = cell["mature_denominator"]
                require(
                    aliases.setdefault(parent, denominator) == denominator,
                    "Inconsistent prompt denominator or suppression",
                )


def validate_funnel(report, end, minimum):
    start = timestamp(report["since"], midnight=True)
    require(1 <= (end - start).days <= 400, "Notification window must span 1–400 days")
    require(report["open_eligible_denominator"] == "not derivable", "Unexpected open eligibility contract")
    require(report["denominators"] == FUNNEL_DENOMINATORS, "Unexpected notification denominator contract")
    groups = cell_map(report["groups"], NOTIFICATION_GROUPS)
    require("overall" in groups, "Expected the overall notification group")
    for group in groups.values():
        validate_funnel_group(group, minimum)
    validate_prompts(report["permission_prompts"], minimum)
    return start, groups["overall"]


def display_count(value):
    return f"{value:,}" if type(value) is int else "Suppressed"


def display_cell(cell, *, count_only=False):
    if cell is None:
        return ("Unavailable", "—", "—") if count_only else ("Unavailable",) * 3
    if "count" in cell:
        return display_count(cell["count"]), "—", "—"
    percent = cell["percent"]
    return (
        display_count(cell["numerator"]),
        display_count(cell["mature_denominator"]),
        f"{percent:g}%" if percent is not None else "Unavailable",
    )


def render_brief(growth, funnel):
    object_with_fields(growth, GROWTH_FIELDS)
    object_with_fields(funnel, FUNNEL_FIELDS)
    minimum = validate_metadata(growth)
    require(minimum == validate_metadata(funnel), "Reports must share the same minimum cell")
    end = timestamp(growth["as_of"], midnight=True)
    require(end == timestamp(funnel["as_of"], midnight=True), "Reports must share the same as-of")
    cutoff, cohort = validate_growth(growth, end, minimum)
    start, overall = validate_funnel(funnel, end, minimum)

    lines = [
        f"# Growth Gate 1 aggregate brief — {end.date()}",
        "",
        f"Common cutoff {end.date()} 00:00 UTC (exclusive). Minimum cell {minimum:,}.",
        "Both reports exclude staff, superusers and configured accounts/domains. Suppressed means withheld "
        "by the producer. Unavailable means the field or rate was not released. A shown 0 is an explicit "
        "report value. A dash marks a field that does not apply.",
        "",
        "## Activation and return",
        "",
        f"All eligible accounts signed up before {cutoff.date()} 00:00 UTC (exclusive). "
        f"Eligible accounts: {display_count(cohort['population'])}.",
        f"Activation data cutoff: {(end - timedelta(days=1)).date()} 00:00 UTC (24h ingestion lag). "
        f"Latest global non-lifecycle analytics hour: {freshness(growth['data_freshness'], end)}.",
        "This hour can include excluded accounts and does not establish cohort eligibility or data completeness.",
        "Activation uses elapsed time. Returns use closed local calendar days and meaningful actions. "
        "A 31-day UTC signup gap can still leave some D30 windows open.",
        "",
        "| Metric | Accounts | Mature eligible accounts | Immature accounts excluded | Rate |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name, label in GROWTH_ROWS.items():
        cell = cohort["metrics"].get(name)
        n, d, rate = display_cell(cell)
        immature = display_count(cell["immature"]) if cell is not None else "Unavailable"
        lines.append(f"| {label} | {n} | {d} | {immature} | {rate} |")
    lines.extend([
        "",
        "Acquisition source is unavailable for parish QR, email and social. "
        "Apple, Google and password describe sign-in methods. Source attribution is a future G4 dependency. "
        "Coverage begins with eligible accounts and excludes guest activity.",
        "",
        "## Notifications",
        "",
        f"Overall recorded lifecycle events from {start.date()} 00:00 UTC (inclusive) to "
        f"{end.date()} 00:00 UTC (exclusive).",
        f"Latest recorded eligible lifecycle hour: {freshness(funnel['data_freshness'], end, start)}.",
        "This hour reflects eligible lifecycle activity within the notification window and does not establish "
        "collection completeness.",
        "",
        "| Metric | Count | Denominator | Denominator or count unit | Rate |",
        "| --- | ---: | ---: | --- | ---: |",
    ])
    for name, (label, unit) in NOTIFICATION_ROWS.items():
        n, d, rate = display_cell(overall.get(name), count_only=name in NOTIFICATION_COUNTS)
        lines.append(f"| {label} | {n} | {d} | {unit} | {rate} |")
    lines.extend([
        "",
        "Device delivery is unknown. Provider acceptance records provider response. Receipt OK records "
        "handoff to the platform push service. Receipt coverage can be incomplete due to ledger limits, "
        "expiry, telemetry gaps or pending receipts at cutoff.",
        "Opens are reported by logged-in clients with compatible telemetry. Eligible client coverage is "
        "unknown, so an open rate is unavailable. Tap and cold start include matched and unmatched opens. "
        "Opens for sends before the window can appear unmatched.",
        "Associations match recorded opens and actions within the report window. An earlier recorded "
        "action in the same action group can disqualify a user even if it predates the window. "
        "Opens in the final 30 minutes may have incomplete follow-up at the cutoff. Missing open "
        "sessions can permit time-only matching. Treat these rates as observational.",
        "",
        "### Destination results",
        "",
        "Destination results count recognized route events, including events without a matched send. "
        "The denominator spans all recognized destination families and results overall. Opened records "
        "the reported routing result, without establishing completed practice.",
        "",
        "| Destination and result | Events | Denominator | Denominator unit | Rate |",
        "| --- | ---: | ---: | --- | ---: |",
    ])
    for name, (label, unit) in DESTINATION_ROWS.items():
        n, d, rate = display_cell(overall.get(name))
        lines.append(f"| {label} | {n} | {d} | {unit} | {rate} |")
    lines.extend([
        "",
        "### Permission prompts",
        "",
        "Counts are distinct users within each trigger and stage. A user can appear in multiple choices or "
        "triggers. Unmatched users reported a recognized selection or OS result without its required "
        "preceding stage recorded in the window. OS results describe the permission response recorded by "
        "the client. Prompt counts use separate denominators and cannot establish a link to later practice.",
        "",
        "| Trigger | Stage | Users | Denominator | Denominator or count unit | Rate |",
        "| --- | --- | ---: | ---: | --- | ---: |",
    ])
    for trigger, trigger_label in PROMPT_TRIGGERS.items():
        for row, (label, unit, parent) in PROMPT_ROWS.items():
            cell = funnel["permission_prompts"].get(f"{trigger}:{row}")
            n, d, rate = display_cell(cell, count_only=parent is None)
            lines.append(f"| {trigger_label} | {label} | {n} | {d} | {unit} | {rate} |")
    lines.extend(["", "Review overlapping windows, cutoffs and prior releases together for differencing before sharing."])
    return "\n".join(lines) + "\n"


def unique_object(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "Duplicate JSON field")
    return value


def read_report(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_object)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("growth_cohorts_json", type=Path)
    parser.add_argument("notification_funnel_json", type=Path)
    args = parser.parse_args()
    try:
        brief = render_brief(read_report(args.growth_cohorts_json), read_report(args.notification_funnel_json))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        parser.exit(2, "growth brief: could not read two aggregate JSON reports\n")
    except ValueError as exc:
        parser.exit(2, f"growth brief: {exc}\n")
    print(brief, end="")


if __name__ == "__main__":
    main()
