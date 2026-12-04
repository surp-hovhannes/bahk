# Growth Gate 1 aggregate brief

Owner Sahak. The brief combines existing sanitized JSON outputs for activation,
return and notification lifecycle coverage. The formatter runs offline with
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
notification group. It carries through released values, marks producer-hidden
cells as suppressed and leaves missing cells and unreleased rates unavailable.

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

### Evidence available at the December 4 handoff

No current pair of sanitized exports was supplied. December metrics remain
unavailable pending an authorized bounded read-only run of both commands above.
The October 21 mature cohort and October 22 staff notification probe are dated
historical evidence. The probe observed provider acceptance, receipts and a
matched warm iPhone open and destination. Device delivery, a population open
rate and December installed-client behavior remain unverified.

See [growth cohort semantics](growth-cohorts.md) and [notification funnel
semantics](notification-funnel.md) for the producer definitions.
