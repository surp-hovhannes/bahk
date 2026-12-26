"""Coordinate calendar writers until Day has a unique (church, date) constraint."""

from django.db import transaction

from hub.models import Church, Day


def lock_church_for_day_creation(church_id):
    """Hold this lock from the missing-day check through insertion in one transaction."""
    return Church.objects.select_for_update(no_key=True).get(pk=church_id)


def get_or_create_calendar_day(church, date):
    try:
        return Day.objects.get(church=church, date=date)
    except Day.DoesNotExist:
        # Another writer may have inserted the day while we waited for the lock.
        with transaction.atomic():
            lock_church_for_day_creation(church.pk)
            day, _ = Day.objects.get_or_create(church=church, date=date)
            return day
