# Local push delivery release

Obtain separate approvals for merge, migration and go-live. Before cutover, record
the original schedules and enabled flags. Pause automatic push producers and
drain queued work on old workers. Avoid overlap by waiting until every local
date already served by old producers has ended in the affected zones. Allow
seven days since any old encouragement if the full rolling cap must be guaranteed
from day one. Keep the shared cache intact.

Apply notifications.0008 before starting new code. Replace all web processes and
workers before starting new beat or resuming producers. Old workers lack the prayer update
task and reject the new claim_ids argument, and old producers bypass delivery
claims. New workers still send jobs that old producers queued.

A scheduled push that waits more than an hour in the queue is dropped, so do
not resume producers until workers are running.

## Required database schedule changes at go-live

Find the existing django_celery_beat PeriodicTask rows by exact task path.
Assign an all-day crontab with minute */15 and all other fields * to each.
Preserve each enabled flag. Do not edit a shared CrontabSchedule in place.

| Task | Expected state |
| --- | --- |
| notifications.tasks.send_daily_fast_push_notification_task | Enabled |
| notifications.tasks.send_ongoing_fast_push_notification_task | Enabled |
| notifications.tasks.send_upcoming_fast_push_notification_task | Disabled |

Verify one row per path and check its next run. These rows are maintained by
hand. Without this change only people in the 08–10 local window at the old
run time can receive a push. Never add these paths to beat_schedule, which
could create enabled rows.

Then restore every enabled flag recorded at the start. Beat sync does not turn a
paused row back on, so a missed row stops that push without an error. Confirm
maintain-push-deliveries is enabled: held prayer updates depend on it.

Verify beat sync sets quarter-hour polling for feast, weekly requests,
evening prayer, delivery maintenance and the three existing encouragement
rows. Confirm join, inactivity and activity feed remain disabled.

After seven days without any old re-engagement producers, remove the legacy
cache lookup in claim_encouragement in a follow-up release.

For rollback, pause producers, drain new jobs with new workers, restore saved
schedules and flags, and disable maintenance before reverting workers and beat.
Avoid replay of already served dates. Leave the additive table in place to
preserve claims and pending updates. Reversing 0008 drops both. Older code can
still delete accounts because the table has no database constraint on the user,
but it leaves that person's rows (IDs and event keys only) behind. If the
rollback is permanent, drop the table with separate approval.
