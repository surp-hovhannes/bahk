# Growth Gate 1 aggregate brief

Owner Sahak. The brief combines existing sanitized JSON outputs for activation,
return, notification lifecycle and permission prompt coverage. The formatter runs offline with
Python 3.11+ and uses only the standard library.

## Prepare the two inputs

Use the existing authorized read-only reporting route in the project runtime.
Choose one exclusive UTC as-of date and a common minimum cell of at least 10.
Use an all-signups cohort with an exclusive signup cutoff at least 31 days
before as-of. A local UTC offset change can leave a 30-day return window open
at the 31-day cutoff. The brief shows the producer's mature denominator and
excluded immature count for each metric, with suppression preserved.
Use a bounded notification window and record the actual window in
the handoff. For a synthetic December 4, 2026 example, the corresponding
parameters are shown below. The shell helper sends Django startup messages and
command diagnostics to stderr. It writes the report to stdout only after the
command succeeds and returns a nonzero status on failure.

```sh
report_json() {
    python3 - "$@" <<'PY'
import io
import os
import sys
from contextlib import redirect_stdout

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bahk.settings")
report = io.StringIO()
with redirect_stdout(sys.stderr):
    import django
    from django.core.management import call_command

    django.setup()
    call_command(*sys.argv[1:], stdout=report, stderr=sys.stderr)

sys.stdout.write(report.getvalue())
PY
}

report_json growth_cohorts --as-of 2026-12-04 --signups-before 2026-11-03 --granularity all --min-cell 10 --format json > growth.json &&
    report_json notification_funnel --as-of 2026-12-04 --since-days 30 --min-cell 10 --format json > notifications.json
```

Check that the export pair succeeded before rendering. Keep the exports in
restricted storage. Use only JSON emitted by those two commands. The
notification producer caps candidate lifecycle rows at 200,000.
If that guard trips, choose a shorter window for the same as-of and retain that
window in the brief. If either export is unavailable, report the blocker and the
missing input. A failed export or missing report provides no evidence of zero
activity. These two commands have separate read snapshots, so a common cutoff
aligns their time boundaries. A saved pair is the reproducible input for the
offline brief.

## Render and review

From the repository root, run:

```sh
python3 scripts/growth_brief.py growth.json notifications.json > growth-brief.md
```

Check the exit status before sharing the output. The formatter checks the report
shape, dates, maturity, minimum cell and consistency of released cells.
For the producer's nested activation and return windows, it rejects released
numerators with the same mature denominator and a positive difference below
the minimum cell. The producer remains the authority for privacy protection, including contributor
counts, complements and cross-group suppression. Supply neither raw telemetry
nor a hand-edited export. The brief uses the all-signups cohort and overall
notification group, plus prompt rows for the fixed producer triggers. It
carries through released values, marks producer-hidden cells as suppressed
and leaves missing cells and unreleased rates unavailable. Tap and cold-start
counts include unmatched opens. Destination results use all recognized
destination events overall, including events without a matched send. Prompt
choices are distinct users with a preceding shown for the same trigger. OS
outcomes use users with a preceding Enable selection. Unmatched prompt stages
count users lacking the prerequisite in the window. Users can appear in
multiple choices and triggers. The report puts these populations side by side
without linking prompt users to sends, opens or practice.

Review before sharing alongside earlier exports. Changing cutoffs, thresholds,
windows or granularities and releasing the results together can expose hidden
counts through differencing. Staff probes are separate operational evidence
and staff exclusion is expected. The cohort freshness hour comes from the global
non-lifecycle analytics stream before as-of and can include excluded accounts.
It gives no evidence of cohort eligibility. The notification freshness hour
comes from eligible lifecycle activity within its own window. Collection
completeness and installed-client rollout need separate evidence.

### Synthetic output excerpt for December 4, 2026

Signup cutoff November 3 UTC. Notification window November 4 through December 4
UTC (exclusive end). All values below are synthetic or deliberately missing.

| Metric | Count | Denominator | Rate |
| --- | ---: | ---: | ---: |
| Meaningful activation within 24h | 480 | 1,200 mature accounts | 40% |
| Exact local-day D7 return | Suppressed | 1,200 mature accounts | Unavailable |
| Exact local-day D30 return | Unavailable | Unavailable | Unavailable |
| Provider acceptance | Suppressed | Suppressed attempted tokens | Unavailable |
| Matched reported opens | 0 | — | — |

Run the synthetic checks with `python3 -B -m unittest -v scripts.test_growth_brief`.

## G1 review evidence

Owner Sahak. These checks cover RN [#459](https://github.com/surp-hovhannes/bahk_react_native/issues/459)
and [#460](https://github.com/surp-hovhannes/bahk_react_native/issues/460).
RN references are pinned to main at `8afd0da64d6782526401135633e709628486d3b9`.
Bahk producer and dashboard evidence comes from base main at
`4430c10a904a81631c9e9e8f1cb54e8cf2994f82`. The
[RN CI run](https://github.com/surp-hovhannes/bahk_react_native/actions/runs/45442819961)
establishes Jest coverage on that source revision. Device and installed-client
behavior requires separate evidence.

| Acceptance | Evidence to review | Limits and sanity checks |
| --- | --- | --- |
| #459 True UI screen views | RN [screen tracker](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/services/screenViewTracker.test.ts), [restored session](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/services/restoreScreenViewSession.test.ts) and [POST envelope](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/api/screenView.test.ts). Bahk [middleware](../../events/tests/test_middleware.py), [screen API](../../events/tests/test_screen_view.py) and [report semantics](../../events/tests/test_event_semantics.py) cover GET noise, authenticated POST and legacy filtering. | Follow the [screen-view deployment sanity check](event-schema.md#true-ui-screen-views-and-privacy). Compare authenticated fixture GETs with one explicit screen-view POST. Verify stable v2 `client_ui` labels and privacy fields. Compare cohorts within a consistent instrumented era. October 20 is the documented merge boundary, with rollout affecting later coverage. Historical reads filter legacy views without rewriting stored events. |
| #459 Activation and return | [Cohort tests](../../events/tests/test_growth_cohorts.py) cover meaningful actions, signup cutoff, UTC offsets, DST, mature denominators, excluded accounts and nested-window suppression. [Cohort definitions](growth-cohorts.md) distinguish elapsed activation from local-day return. | Check each denominator against the mature window and keep suppression with the count and rate. Account creation, lifecycle events, incidental screen exposure and API traffic are outside meaningful activation. A recorded view is a return signal with limited evidence of actual practice. Guest activity is outside this measurement. Apple, Google and password are sign-in methods. Parish QR, email and social source attribution remains a G4 dependency. |
| #459 Dashboard sanity | [Dashboard docs](../ADMIN_ANALYTICS.md), [dashboard tests](../../events/tests/test_admin_dashboards.py) and [shared lifecycle exclusions](../../events/tests/test_notification_lifecycle.py). | In a controlled environment, hold the reporting window, timezone and staff exclusion constant. Check that legacy screens do not add app active users, current v2 views appear under their stable labels, and lifecycle rows do not inflate engagement. Compare date and population filters before comparing totals. Dashboard activity totals and mature cohort denominators measure different populations. This review inspected the source and tests. |
| #460 Prompt and client route telemetry | RN [prompt events](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/services/notificationPromptEvents.test.ts), [prompt retry and auth transitions](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/hooks/useNotificationPrompt.test.tsx), [tap/cold start and auth restoration](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/services/notificationRoutingEvents.test.ts) and [authenticated allowlisted POST](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/api/notificationEvents.test.ts). Bahk [tracking tests](../../events/tests/test_notification_tracking.py) exercise switch, fixed payload and privacy fields, correlation and deduplication. | RN fixtures mock native responses. Installed iOS and Android warm taps, process-terminated cold starts, permission grant/denial, and delayed auth restoration with a consumed response are open checks. Verify one recorded open and destination per exercised entry plus no replay after later initialization. Exercise a legacy push without telemetry and verify routing remains intact. |
| #460 Send, receipt, open, route and practice association | [Producer tests](../../events/tests/test_notification_funnel.py) cover matched receipts, wrong-user opens, excluded accounts, unknown categories, prompt prerequisites, attribution/session cutoffs and disclosure relationships. The producer-to-brief fixture and [standalone checks](../../scripts/test_growth_brief.py) exercise rendered rows and fail-closed input. | Attempts count message × token records, receipt coverage uses accepted tickets with IDs, and receipt outcomes use matched receipts. Device delivery and eligible installed-client coverage are unknown. Tap and cold start are event counts. Practice rates use distinct users with correlated opens and are observational. Prompt stages use separate populations and yield no prompt-to-practice rate. |

### Dated evidence and follow-up

- The October 21 mature production run and October 22 staff probe are
  historical evidence in the G1 handoff. The probe observed provider
  acceptance, receipts and a matched warm iPhone open and destination. It
  cannot establish device delivery, a population rate or current native coverage.
- A bounded read-only export pair for December 4 was saved in restricted
  operator storage. Keep actual counts in the restricted brief. Notification
  suppression must be carried through to the rewritten brief. Rerender the
  saved pair offline for the PR review and review it alongside prior releases.
- For RN follow-up, use an approved device fixture with a known build and
  telemetry configuration. Capture the platform and OS version, app state,
  restored auth state, route result and whether reinitialization replays the
  response. Verify native permission outcomes separately on each platform,
  including channel creation before the Android runtime permission request.
  The current [registration fixture](https://github.com/surp-hovhannes/bahk_react_native/blob/8afd0da64d6782526401135633e709628486d3b9/__tests__/services/notifications-registration.test.ts)
  defaults to mocked iOS for registration. A focused RN follow-up can cover
  Android channel order, the requested permission and the reported OS result. Historical warm
  iPhone evidence and mocked entry coverage leave current native cold-start
  and Android coverage open. The rollout and release decision stays separate.
