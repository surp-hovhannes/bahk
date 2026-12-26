# Staff fast scheduling

Both POST endpoints require DRF `IsAdminUser` (staff, across churches). Send a JSON object.
**Omitting `dry_run` executes the change.** Set it to `true` for the same validation and
conflict checks without saving, deleting, touching storage or scheduling cache invalidation.
A preview reserves no dates. Both endpoints reject unknown keys and require JSON booleans.

## POST /api/fasts/schedule/

```json
{
  "source_fast_id": 153,
  "year": 2027,
  "dates": ["2027-12-30", "2027-12-31", "2028-01-01", "2028-01-02", "2028-01-03", "2028-01-04"],
  "has_day_zero": false,
  "culmination_feast_date": "2028-01-06",
  "dry_run": true
}
```

Supply a positive integer source ID, integer year (2024–3000), 1–366 distinct
`YYYY-MM-DD` dates, a day-zero flag and a feast date or null. Dates may be unordered
and non-contiguous. The earliest date determines the year. The last date must be
less than 366 days after the first. Only listed days are assigned.

The new fast inherits the church, URL, image filename, cached thumbnail metadata,
base text and entire translation object. Optional `overrides` replaces individual
values, for example `{"description":{"hy":"…"}}`. Each text field accepts `en` (base)
and/or `hy` (Armenian). Non-blank strings are preserved verbatim. Limits apply
per language to `name` and `culmination_feast` (128), and
`culmination_feast_salutation` and `culmination_feast_message_attribution` (256).
`description`, `invitation` and `culmination_feast_message` are text fields.

Omit `overrides.url` to copy the source link. Set it to an HTTP or HTTPS URL
of up to 2048 characters to replace the link, or use `"overrides": {"url": null}`
to clear it. The link is shared across languages. Invalid values, including
empty strings and language objects, return 400 on `overrides`. Both preview and
creation return the resolved `url`, including `null` when cleared.

Success returns 201 (200 for preview) with `dry_run`, `source_fast_id`, `fast_id`
(null for preview), `church_id`, `year`, `has_day_zero`, `culmination_feast_date`,
`start_date`, `end_date`, `date_count`, `text` (each field with stored en and hy
values), `url`, `image` (file name), `days` and `warnings`. Each day in chronological
order reports `date`, `action` (reuse or create), and counts for `readings` and
`devotionals`. A free day with devotionals triggers a warning and will block undo.
No related content, memberships, intentions or email records are copied.
Creation uses the existing internal FAST_CREATED signal and sends no push, email or feed item.

Invalid inputs, including missing sources, return 400 with field errors.
Conflicts return 409 with `code` and `detail`. The checks run in this order.

| Code | Additional data |
| --- | --- |
| fast_exists | existing_fast_id for the resolved English name, church and year |
| date_belongs_to_fast | conflicts with date and fast_id |
| duplicate_days | conflicts with date and day_ids |
| feast_date_taken | existing_fast_id in the same church |
| integrity_conflict | Database integrity failure |

The transaction locks the source, church and matching days. The church lock
serializes scheduling requests even when the dates have no rows yet. The daily
readings endpoint and prewarm task recheck missing dates under this lock. Other
calendar writers must follow the same locking convention to guarantee uniqueness.

## POST /api/fasts/{id}/unschedule/

Send `{"dry_run":true}` to preview or `{}` to execute. Success returns 200 with
`dry_run`, `fast_id`, `name`, `year`, `church_id` and sorted `released_dates`.
An unknown fast returns 404. Execution clears day assignments and deletes the fast
atomically, keeping days, readings and the shared image file. Both operations
invalidate the church fast list after commit. As with admin edits, cached fast
lists and detail responses can lag behind changes for up to the cache TTL (15 minutes).
The by-date and by-feast-date endpoints stack an ID cache and a page cache, so they
can lag for up to about 30 minutes.

A 409 `fast_has_dependents` includes `detail` and a `blockers` object with nonzero
counts for participants (current and former, counted once), intentions (including inactive), devotionals on assigned
days, devotional_sets, post_fast_emails, post_fast_deliveries, promo_emails
(either fast reference, counted once), prayers, patristic_quotes and bookmarks.
The daily map task can generate participant maps even for empty fasts. These
derived maps do not block undo and are deleted with the fast.
Releasing days before deletion would erase the end date in former participants' history.
Cross-church day links return 409 `integrity_conflict` to prevent unintended release.

Undo locks the fast and its days. Because generic bookmarks lack a foreign key,
the bookmark API locks and rechecks the same fast in the transaction that inserts
the bookmark. If undo wins, bookmark creation returns 400. If creation wins,
the bookmark blocks undo.
