"""Claim automatic pushes before publishing to Celery."""

from collections import defaultdict
from datetime import time, timedelta

import pytz

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from hub.models import Profile

from .constants import NOTIFICATION_TYPE_FILTERS
from .models import PushDelivery

PACIFIC = pytz.timezone("America/Los_Angeles")
WINDOWS = {
    "nudge_nonjoin": (time(9), time(10)),
    "nudge_inactive": (time(10), time(11)),
    "nudge_activity_feed": (time(11), time(12)),
    "daily_fast": (time(8), time(10)),
    "ongoing_fast": (time(8), time(10)),
    "upcoming_fast": (time(8), time(10)),
    "culmination_feast": (time(8, 30), time(10, 30)),
    "prayer_nudge": (time(19), time(20, 30)),
    "weekly_prayer_requests": (time(18), time(20)),
}
# A scheduled push still queued after this long is dropped, not sent late.
CLAIM_LIFETIME = timedelta(hours=1)
PRAYER_UPDATES = ("prayer_thanks", "prayer_request_completed")
REENGAGEMENT = {"nudge_inactive", "nudge_activity_feed"}


def local_now(now, zone):
    try:
        # Profile validation accepts case variants and stores the original spelling.
        tz = pytz.timezone(zone) if zone else PACIFIC
        if tz is pytz.UTC:
            tz = PACIFIC
    except pytz.UnknownTimeZoneError:
        tz = PACIFIC
    return now.astimezone(tz)


def awake(local):
    return 8 <= local.hour < 21


def audience(kind, now, *, window=None):
    """Group by recipient date, including Sunday across the UTC date line."""
    profiles = Profile.objects.filter(user__is_active=True, **{NOTIFICATION_TYPE_FILTERS[kind]: True})
    start, end = WINDOWS[window or kind]
    groups = defaultdict(dict)
    for uid, zone in profiles.values_list("user_id", "timezone"):
        local = local_now(now, zone)
        if start <= local.time() < end and (kind != "weekly_prayer_requests" or local.weekday() == 6):
            groups[local.date()][uid] = local.tzinfo
    return groups


def insert_claims(rows):
    # Each contender generates different UUIDs. Only the winner's IDs exist
    # after ON CONFLICT DO NOTHING, even if another worker won part of a batch.
    if not rows:
        return {}
    PushDelivery.objects.bulk_create(rows, ignore_conflicts=True)
    return dict(PushDelivery.objects.filter(pk__in=[r.pk for r in rows]).values_list("user_id", "pk"))


def claim_day(kind, day, users, now):
    return insert_claims([
        PushDelivery(user_id=uid, kind=kind, occasion=f"{kind}:{day}", created_at=now, pending=True)
        for uid in sorted(users)
    ])


@transaction.atomic
def claim_encouragement(kind, users, now, event=None):
    # Serialize the rolling count even when concurrent jobs straddle midnight.
    profiles = Profile.objects.select_for_update(of=("self",)).filter(
        user_id__in=users, user__is_active=True, receive_encouragement_push_notifications=True,
    ).order_by("user_id")
    dates = {}
    for uid, zone in profiles.values_list("user_id", "timezone"):
        local = local_now(now, zone)
        if awake(local):
            dates[uid] = local.date()
    if dates and kind in REENGAGEMENT:
        # Remove seven days after the last old producer stops writing these keys.
        legacy = {f"bahk:reengagement_nudge:{uid}": uid for uid in dates}
        for key in cache.get_many(list(legacy)):
            dates.pop(legacy[key])
    recent = PushDelivery.objects.filter(
        user_id__in=dates, encouragement_day__isnull=False, created_at__gt=now - timedelta(days=7),
    )
    counts = defaultdict(int)
    for uid, prior in recent.values_list("user_id", "kind"):
        counts[uid] += 1
        if counts[uid] >= 3 or (kind in REENGAGEMENT and prior in REENGAGEMENT):
            dates.pop(uid, None)
    return insert_claims([
        PushDelivery(user_id=uid, kind=kind, occasion=f"{kind}:{event or day}",
                     encouragement_day=day, created_at=now, pending=True)
        for uid, day in dates.items()
    ])


def record_update(request_id, users, thanks_id=None):
    """A request completes once. Each thank-you event has its own ID."""
    from .tasks import flush_prayer_updates

    now = timezone.now()
    kind = "prayer_thanks" if thanks_id is not None else "prayer_request_completed"
    occasion = f"{kind}:{request_id}:{thanks_id or ''}"
    with transaction.atomic():
        profiles = Profile.objects.select_for_update(of=("self",)).filter(
            user_id__in=users, user__is_active=True, receive_prayer_updates_push_notifications=True,
        ).order_by("user_id")
        claims = insert_claims([
            PushDelivery(user_id=uid, kind=kind, occasion=occasion, created_at=now, pending=True)
            for uid in profiles.values_list("user_id", flat=True)
        ])
        if claims:
            transaction.on_commit(lambda: flush_prayer_updates(occasion), robust=True)


def cancel_prayer_updates(request_id):
    from django.db.models import Q

    PushDelivery.objects.filter(
        Q(occasion=f"prayer_request_completed:{request_id}:") |
        Q(occasion__startswith=f"prayer_thanks:{request_id}:"),
        pending=True,
    ).update(pending=False)


def ready_updates(occasion=None):
    """Only the consuming worker clears pending. A broker failure needs no repair."""
    pending = PushDelivery.objects.filter(pending=True, kind__in=PRAYER_UPDATES)
    if occasion:
        pending = pending.filter(occasion=occasion)
    now = timezone.now()
    groups = defaultdict(list)
    cancelled = []
    for row in pending.select_related("user__profile").order_by("pk"):
        profile = getattr(row.user, "profile", None)
        if row.user.is_active and profile and profile.receive_prayer_updates_push_notifications:
            if not awake(local_now(now, profile.timezone)):
                continue
            groups[row.occasion].append(row.user_id)
            continue
        # Keep a tombstone for cancelled events so replay cannot resurrect them.
        cancelled.append(row.pk)
    PushDelivery.objects.filter(pk__in=cancelled).update(pending=False)
    return groups
