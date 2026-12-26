"""Staff calendar operations. Preview and execution share all conflict checks."""

from collections import defaultdict
from copy import deepcopy

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q

from learning_resources.models import Bookmark
from notifications.models import PostFastEmailDelivery, PostFastEncouragementEmail, PromoEmail

from hub.models import Day, Devotional, Fast, Reading
from hub.services.calendar_days import lock_church_for_day_creation

TEXT_FIELDS = (
    "name",
    "description",
    "culmination_feast",
    "culmination_feast_salutation",
    "culmination_feast_message",
    "culmination_feast_message_attribution",
)


class Conflict(Exception):
    def __init__(self, code, detail, **extra):
        super().__init__(detail)
        self.data = {"code": code, "detail": detail, **extra}


def invalidate_after_commit(church_id):
    from hub.views.fast import FastListView, get_cache_key

    def invalidate_list():
        FastListView().invalidate_cache(church_id)

    def invalidate_date_ids():
        # New page variants must not start another TTL from stale IDs. Include
        # every timezone and the implicit current date (date_str=None).
        if hasattr(cache, "delete_pattern"):
            for prefix in ("fast_by_date", "fast_by_feast_date"):
                cache.delete_pattern(get_cache_key(prefix, church_id, "*"))

    transaction.on_commit(invalidate_list, robust=True)
    transaction.on_commit(invalidate_date_ids, robust=True)


def day_counts(model, ids):
    return dict(model.objects.filter(day_id__in=ids).values_list("day_id").annotate(total=Count("pk")))


def plan_days(church_id, dates):
    grouped = defaultdict(list)
    rows = Day.objects.select_for_update().filter(church_id=church_id, date__in=dates).order_by("date", "pk")
    for row in rows:
        grouped[row.date].append(row)
    occupied = [{"date": row.date, "fast_id": row.fast_id} for row in rows if row.fast_id]
    if occupied:
        raise Conflict("date_belongs_to_fast", "Dates are already assigned to a fast.", conflicts=occupied)
    duplicates = [
        {"date": day, "day_ids": [row.pk for row in matches]} for day, matches in grouped.items() if len(matches) > 1
    ]
    if duplicates:
        raise Conflict("duplicate_days", "Multiple days exist for the same date.", conflicts=duplicates)

    existing = {row.date: row.pk for row in rows}
    readings = day_counts(Reading, existing.values())
    devotionals = day_counts(Devotional, existing.values())
    actions, warnings = [], []
    for day in dates:
        pk = existing.get(day)
        count = devotionals.get(pk, 0)
        if count:
            warnings.append(f"{day} has {count} existing devotional(s). These will block unscheduling.")
        actions.append(
            {"date": day, "action": "reuse" if pk else "create", "readings": readings.get(pk, 0), "devotionals": count}
        )
    return existing, actions, warnings


@transaction.atomic
def schedule(*, source_fast_id, year, dates, has_day_zero, culmination_feast_date, overrides, dry_run):
    source = Fast.objects.select_for_update(no_key=True).get(pk=source_fast_id)
    # Day has no (church, date) uniqueness constraint. Lock even when all dates are new.
    church = lock_church_for_day_creation(source.church_id)
    columns = {field: getattr(source, field) for field in TEXT_FIELDS}
    translations = deepcopy(source.i18n)
    for field, values in overrides.items():
        if "en" in values:
            columns[field] = values["en"]
        if "hy" in values:
            if translations is None:
                translations = {}
            translations[f"{field}_hy"] = values["hy"]

    fasts = Fast.objects.filter(church=church)
    match = fasts.filter(name=columns["name"], year=year).first()
    if match:
        raise Conflict("fast_exists", "This fast already exists for that year.", existing_fast_id=match.pk)
    existing, actions, warnings = plan_days(church.pk, dates)
    if culmination_feast_date:
        match = fasts.filter(culmination_feast_date=culmination_feast_date).first()
        if match:
            raise Conflict("feast_date_taken", "The feast date is already assigned.", existing_fast_id=match.pk)

    fast_id = None
    if not dry_run:
        fast = Fast.objects.create(
            church=church,
            year=year,
            has_day_zero=has_day_zero,
            culmination_feast_date=culmination_feast_date,
            url=source.url,
            i18n=translations,
            **columns,
        )
        fast_id = fast.pk
        # Bypass thumbnail generation and the post-save thumbnail receiver.
        Fast.objects.filter(pk=fast_id).update(
            image=source.image.name,
            cached_thumbnail_url=source.cached_thumbnail_url,
            cached_thumbnail_updated=source.cached_thumbnail_updated,
        )
        Day.objects.filter(church=church, pk__in=existing.values()).update(fast=fast)
        Day.objects.bulk_create([Day(church=church, date=d, fast=fast) for d in dates if d not in existing])
        invalidate_after_commit(church.pk)

    return {
        "dry_run": dry_run,
        "source_fast_id": source.pk,
        "fast_id": fast_id,
        "church_id": church.pk,
        "year": year,
        "has_day_zero": has_day_zero,
        "culmination_feast_date": culmination_feast_date,
        "start_date": dates[0],
        "end_date": dates[-1],
        "date_count": len(dates),
        "text": {key: {"en": value, "hy": (translations or {}).get(f"{key}_hy")} for key, value in columns.items()},
        "url": source.url,
        "image": source.image.name,
        "days": actions,
        "warnings": warnings,
    }


def blocker_counts(fast):
    # Clearing days before pre_delete would erase the end date in historical
    # participation snapshots. Count each current or former participant once.
    participants = (
        fast.profiles.order_by().values_list("pk").union(fast.participations.order_by().values_list("profile_id"))
    )
    counts = {
        "participants": participants.count(),
        "intentions": fast.intentions.count(),
        "devotionals": Devotional.objects.filter(day__fast=fast).count(),
        "devotional_sets": fast.devotional_sets.count(),
        "post_fast_emails": PostFastEncouragementEmail.objects.filter(fast=fast).count(),
        "post_fast_deliveries": PostFastEmailDelivery.objects.filter(fast=fast).count(),
        "promo_emails": PromoEmail.objects.filter(Q(fast=fast) | Q(joined_fast=fast)).count(),
        "prayers": fast.prayers.count(),
        "patristic_quotes": fast.patristic_quotes.count(),
        "bookmarks": Bookmark.objects.filter(
            content_type__app_label="hub", content_type__model="fast", object_id=fast.pk
        ).count(),
    }
    return {name: count for name, count in counts.items() if count}


@transaction.atomic
def unschedule(fast_id, *, dry_run):
    fast = Fast.objects.select_for_update().get(pk=fast_id)
    days = fast.days.select_for_update().order_by("date", "pk")
    dates = [day.date for day in days]
    if any(day.church_id != fast.church_id for day in days):
        raise Conflict("integrity_conflict", "This fast has days belonging to another church.")
    blockers = blocker_counts(fast)
    if blockers:
        raise Conflict("fast_has_dependents", "This fast still has dependent records.", blockers=blockers)
    result = {
        "dry_run": dry_run,
        "fast_id": fast.pk,
        "name": fast.name,
        "year": fast.year,
        "church_id": fast.church_id,
        "released_dates": dates,
    }
    if not dry_run:
        fast.days.filter(church_id=fast.church_id).update(fast=None)
        fast.delete()
        invalidate_after_commit(fast.church_id)
    return result
