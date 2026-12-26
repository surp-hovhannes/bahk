import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management.color import no_style
from django.db import IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APITestCase

from events.models import Event, EventType, UserActivityFeed
from hub.models import (
    Church,
    Day,
    Devotional,
    DevotionalSet,
    Fast,
    FastIntention,
    FastParticipantMap,
    PatristicQuote,
    Reading,
)
from hub.services.fast_scheduling import TEXT_FIELDS, invalidate_after_commit, plan_days, unschedule
from hub.views.fast import JoinFastView
from learning_resources.models import Bookmark
from learning_resources.serializers import BookmarkCreateSerializer
from notifications.models import PostFastEmailDelivery, PostFastEncouragementEmail, PromoEmail, PushDelivery
from prayers.models import Prayer
from tests.fixtures.test_data import TestDataFactory

URL = "/api/fasts/schedule/"
CACHE = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}


def undo(pk):
    return f"/api/fasts/{pk}/unschedule/"


def payload(source):
    return dict(
        source_fast_id=source.pk,
        year=2027,
        dates=["2028-01-01", "2027-12-31"],
        has_day_zero=True,
        culmination_feast_date="2028-01-06",
    )


@override_settings(CACHES=CACHE)
class SchedulingTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create(username="staff", is_staff=True)
        self.client.force_authenticate(self.staff)
        self.church = Church.objects.create(name="Calendar")
        self.source = Fast.objects.create(
            church=self.church,
            year=2026,
            url="https://example.org/",
            i18n={f"{key}_hy": f"Հայ {key}" for key in TEXT_FIELDS},
            **{key: f"Original {key}" for key in TEXT_FIELDS},
        )
        self.body = payload(self.source)
        self.free = Day.objects.create(church=self.church, date="2027-12-31")

    def post(self, body, url=URL, expected=201):
        response = self.client.post(url, body, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_permissions(self):
        for url, body in [(URL, self.body), (undo(self.source.pk), {})]:
            self.client.force_authenticate(None)
            self.assertIn(self.client.post(url, body, format="json").status_code, [401, 403])
            self.client.force_authenticate(User(username="ordinary", pk=999))
            self.post(body, url, 403)
        self.assertEqual(Fast.objects.count(), 1)

    def test_payloads(self):
        examples = [
            json.loads(line) for line in Path(__file__).with_name("fast_scheduling_2027.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(examples), 14)
        for body in examples:
            pk = body["source_fast_id"]
            Fast.objects.update_or_create(pk=pk, defaults={"name": f"Source {pk}", "year": 2026, "church": self.church})
        # Explicit fixture IDs don't advance the PostgreSQL sequence.
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), [Fast]):
                cursor.execute(sql)
        for body in examples:
            with self.subTest(source=body["source_fast_id"]):
                result = self.post(body)
                fast = Fast.objects.get(pk=result["fast_id"])
                self.assertEqual(fast.has_day_zero, body["has_day_zero"])
                self.assertEqual(
                    [d.isoformat() for d in fast.days.order_by("date").values_list("date", flat=True)], body["dates"]
                )
                self.assertEqual(result["culmination_feast_date"], body["culmination_feast_date"])

    def test_validation(self):
        for key in self.body:
            self.assertIn(key, self.post({k: v for k, v in self.body.items() if k != key}, expected=400))
        for key, values in {
            "source_fast_id": [0, 999999, True, "1", 1.0],
            "year": [2023, 3001, 2028, "2027"],
            "dates": [
                [],
                ["2027-02-29"],
                ["2027-1-01"],
                ["20270101"],
                [1],
                ["2027-01-01"] * 2,
                ["2027-01-01", "2028-01-02"],
                ["2027-01-01"] * 367,
            ],
            "culmination_feast_date": ["", "2028-02-30", False],
            "has_day_zero": [0, "true", None],
            "dry_run": [1, "false"],
            "extra": [False],
            "overrides": [
                [],
                {"name": {}},
                {"name": {"fr": "bad"}},
                {"name": {"en": " "}},
                {"name": {"hy": 5}},
                {"name": {"hy": "x" * 129}},
                {"culmination_feast_message_attribution": {"en": "x" * 257}},
            ],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertIn(key, self.post({**self.body, key: value}, expected=400))
        self.post({}, undo(999999), 404)
        for bad in [{"dry_run": "false"}, {"extra": 1}]:
            self.post(bad, undo(self.source.pk), 400)
        self.assertEqual(Fast.objects.count(), 1)

    def test_unschedule_requires_explicit_json_body(self):
        url = undo(self.source.pk)
        for headers in ({}, {"CONTENT_TYPE": "application/json"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.generic("POST", url, **headers).status_code, 400)
                self.assertTrue(Fast.objects.filter(pk=self.source.pk).exists())
        self.post({}, url, 200)

    def test_preview_no_writes(self):
        with (
            CaptureQueriesContext(connection) as queries,
            patch.object(Fast, "save") as save,
            patch.object(Fast, "delete") as delete,
            self.captureOnCommitCallbacks() as callbacks,
        ):
            preview = self.post({**self.body, "dry_run": True}, expected=200)
            self.assertIsNone(preview["fast_id"])
            self.post({"dry_run": True}, undo(self.source.pk), 200)
        self.assertFalse(callbacks)
        save.assert_not_called()
        delete.assert_not_called()
        for query in queries:
            self.assertNotRegex(query["sql"], r"(?i)\b(INSERT INTO|UPDATE .* SET|DELETE FROM)\b")
        result = self.post(self.body)
        self.assertEqual(preview, {**result, "fast_id": None, "dry_run": True})

    def test_copy_and_undo(self):
        other = Church.objects.create(name="Other")
        other_day = Day.objects.create(church=other, date=self.free.date)
        reading = Reading.objects.create(
            day=self.free, book="Luke", start_chapter=1, end_chapter=1, start_verse=1, end_verse=2
        )
        Fast.objects.filter(pk=self.source.pk).update(
            image="fast_images/a.jpg",
            cached_thumbnail_url="https://example.org/t.jpg",
            cached_thumbnail_updated=timezone.now(),
        )
        self.source.refresh_from_db()
        EventType.objects.update_or_create(code=EventType.FAST_CREATED, defaults={"name": "Created", "is_active": True})
        events = set(Event.objects.values_list("pk", flat=True))
        feed = UserActivityFeed.objects.count()
        storage = self.source.image.storage
        with (
            patch.object(storage, "open") as opened,
            patch.object(storage, "save") as saved,
            patch.object(storage, "delete") as deleted,
            patch.object(storage, "url") as url,
            patch("notifications.utils.send_push_notification") as push,
            patch("celery.app.task.Task.apply_async") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.post(self.body)
            fast = Fast.objects.get(pk=result["fast_id"])
            self.assertEqual(fast.i18n, self.source.i18n)
            for key in TEXT_FIELDS:
                self.assertEqual(
                    result["text"][key], {"en": getattr(self.source, key), "hy": self.source.i18n[key + "_hy"]}
                )
                self.assertEqual(getattr(fast, key), getattr(self.source, key))
            self.assertEqual(fast.url, self.source.url)
            self.assertEqual(result["url"], self.source.url)
            self.assertEqual(fast.image.name, "fast_images/a.jpg")
            self.assertEqual(result["image"], fast.image.name)
            self.assertEqual(fast.cached_thumbnail_url, self.source.cached_thumbnail_url)
            self.assertEqual(fast.cached_thumbnail_updated, self.source.cached_thumbnail_updated)
            self.assertEqual(
                result["days"],
                [
                    {"date": "2027-12-31", "action": "reuse", "readings": 1, "devotionals": 0},
                    {"date": "2028-01-01", "action": "create", "readings": 0, "devotionals": 0},
                ],
            )
            self.assertEqual(
                (result["start_date"], result["end_date"], result["date_count"]), ("2027-12-31", "2028-01-01", 2)
            )
            self.assertEqual(fast.days.filter(church=self.church).count(), 2)
            other_day.refresh_from_db()
            self.assertIsNone(other_day.fast_id)
            ids = list(fast.days.values_list("pk", flat=True))
            preview = self.post({"dry_run": True}, undo(fast.pk), 200)
            self.assertEqual(fast.days.count(), 2)
            released = self.post({}, undo(fast.pk), 200)
            self.assertEqual(released, {**preview, "dry_run": False})
            self.assertEqual(released["released_dates"], sorted(self.body["dates"]))
        for mock in [opened, saved, deleted, url, push, queued]:
            mock.assert_not_called()
        self.assertEqual(
            list(Event.objects.exclude(pk__in=events).values_list("event_type__code", flat=True)),
            [EventType.FAST_CREATED],
        )
        self.assertEqual(UserActivityFeed.objects.count(), feed)
        self.assertFalse(mail.outbox)
        self.assertFalse(PushDelivery.objects.exists())
        self.assertFalse(Fast.objects.filter(pk=fast.pk).exists())
        self.assertEqual(Day.objects.filter(pk__in=ids, fast=None).count(), 2)
        reading.refresh_from_db()
        self.assertEqual(reading.day_id, self.free.pk)
        self.source.refresh_from_db()
        self.assertEqual(self.source.image.name, "fast_images/a.jpg")

    def test_replace_url_with_text_override(self):
        url = "https://example.org/".ljust(2048, "a")
        result = self.post({**self.body, "overrides": {"url": url, "description": {"en": "Updated"}}})
        fast = Fast.objects.get(pk=result["fast_id"])
        self.assertEqual(result["url"], url)
        self.assertEqual(fast.url, url)
        self.assertEqual(fast.description, "Updated")

    def test_clear_url(self):
        result = self.post({**self.body, "overrides": {"url": None}})
        self.assertIsNone(result["url"])
        self.assertIsNone(Fast.objects.get(pk=result["fast_id"]).url)

    def test_dry_run_resolves_url(self):
        for overrides in [{}, {"url": "http://example.org/new"}, {"url": None}]:
            with self.subTest(overrides=overrides):
                result = self.post({**self.body, "dry_run": True, "overrides": overrides}, expected=200)
                self.assertEqual(result["url"], overrides.get("url", self.source.url))
        self.assertEqual(Fast.objects.count(), 1)

    def test_invalid_url_overrides(self):
        url = "https://example.org/"
        for value in [False, 1, [], "", "example.org", "ftp://example.org", "https://", url.ljust(2049, "a"), {"en": url}]:
            with self.subTest(value=value):
                self.assertIn("overrides", self.post({**self.body, "overrides": {"url": value}}, expected=400))

    def test_missing_invitation(self):
        self.source.invitation = None
        del self.source.i18n["invitation_hy"]
        self.source.save(update_fields=["invitation", "i18n"])

        result = self.post(self.body)
        fast = Fast.objects.get(pk=result["fast_id"])
        self.assertIsNone(fast.invitation)
        self.assertNotIn("invitation_hy", fast.i18n)
        self.assertEqual(result["text"]["invitation"], {"en": None, "hy": None})

    def test_invitation_override(self):
        invitation = {"en": "Join us", "hy": "Միացեք մեզ"}
        result = self.post({**self.body, "overrides": {"invitation": invitation}})
        fast = Fast.objects.get(pk=result["fast_id"])
        self.assertEqual(fast.invitation, invitation["en"])
        self.assertEqual(fast.i18n["invitation_hy"], invitation["hy"])
        self.assertEqual(result["text"]["invitation"], invitation)

    def test_single_override(self):
        for language in ["hy", "en"]:
            value = "  Exact wording  "
            result = self.post({**self.body, "overrides": {"description": {language: value}}})
            fast = Fast.objects.get(pk=result["fast_id"])
            expected = self.source.i18n.copy()
            if language == "hy":
                expected["description_hy"] = value
            self.assertEqual(fast.i18n, expected)
            self.assertEqual(fast.description, value if language == "en" else self.source.description)
            self.assertEqual(result["text"]["description"][language], value)
            self.post({}, undo(fast.pk), 200)

    def assert_conflict(self, code, **extra):
        def snapshot():
            return (
                list(Fast.objects.order_by("pk").values()),
                list(Day.objects.order_by("pk").values()),
                Event.objects.count(),
            )

        before = snapshot()
        for dry_run in [True, False]:
            response = self.post({**self.body, "dry_run": dry_run}, expected=409)
            self.assertEqual(response["code"], code)
            self.assertTrue(response["detail"])
            for key, value in extra.items():
                self.assertEqual(response[key], value)
            self.assertEqual(snapshot(), before)

    def test_conflict_priority(self):
        duplicate = Day.objects.create(church=self.church, date=self.free.date, fast=self.source)
        Fast.objects.filter(pk=self.source.pk).update(culmination_feast_date=self.body["culmination_feast_date"])
        self.assert_conflict("date_belongs_to_fast", conflicts=[{"date": self.free.date, "fast_id": self.source.pk}])
        duplicate.fast = None
        duplicate.save()
        self.assert_conflict(
            "duplicate_days", conflicts=[{"date": self.free.date, "day_ids": [self.free.pk, duplicate.pk]}]
        )
        duplicate.delete()
        self.assert_conflict("feast_date_taken", existing_fast_id=self.source.pk)

    def test_repeat(self):
        result = self.post(self.body)
        self.assert_conflict("fast_exists", existing_fast_id=result["fast_id"])

    def test_invalidation_after_commit(self):
        with patch("hub.views.fast.FastListView.invalidate_cache") as invalidate:
            with self.captureOnCommitCallbacks(execute=True):
                result = self.post(self.body)
                invalidate.reset_mock()  # Fast.save also invalidates immediately.
            invalidate.assert_called_once_with(self.church.pk)
            with self.captureOnCommitCallbacks(execute=True):
                self.post({}, undo(result["fast_id"]), 200)
                invalidate.reset_mock()
            invalidate.assert_called_once_with(self.church.pk)

    def test_late_integrity_failure_rolls_back(self):
        with patch.object(Day.objects, "bulk_create", side_effect=IntegrityError):
            self.assertEqual(self.post(self.body, expected=409)["code"], "integrity_conflict")
        self.assertEqual(Fast.objects.count(), 1)
        self.assertEqual(Day.objects.get().fast_id, None)
        self.assertFalse(Event.objects.filter(data__year=2027).exists())

    def test_join_rechecks_fast_when_unschedule_wins_after_validation(self):
        profile = TestDataFactory.create_profile(user=self.staff, church=self.church)
        perform_update = JoinFastView.perform_update

        def unschedule_before_add(view, serializer):
            unschedule(self.source.pk, dry_run=False)
            return perform_update(view, serializer)

        with patch.object(JoinFastView, "perform_update", unschedule_before_add):
            response = self.client.put("/api/fasts/join/", {"fast_id": self.source.pk}, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Fast not found."})
        self.assertFalse(profile.fasts.exists())

    def test_bookmark_rechecks_fast_after_validation(self):
        serializer = BookmarkCreateSerializer(
            data={"content_type": "fast", "object_id": self.source.pk},
            context={"request": SimpleNamespace(user=self.staff)},
        )
        serializer.is_valid(raise_exception=True)
        self.post({}, undo(self.source.pk), 200)
        with self.assertRaises(ValidationError):
            serializer.save()
        self.assertFalse(Bookmark.objects.exists())

    def test_former_participant_history_is_protected(self):
        profile = TestDataFactory.create_profile(user=self.staff, church=self.church)
        fast = Fast.objects.get(pk=self.post(self.body)["fast_id"])
        profile.fasts.add(fast)
        profile.fasts.remove(fast)
        self.assertEqual(self.post({}, undo(fast.pk), 409)["blockers"], {"participants": 1})
        self.assertEqual(fast.days.count(), 2)
        self.assertEqual(fast.participations.get().fast_end_date.isoformat(), "2028-01-01")

    def test_cross_church_day_is_not_released(self):
        other = Church.objects.create(name="Other")
        day = Day.objects.create(church=other, fast=self.source, date="2026-01-01")
        self.assertEqual(self.post({}, undo(self.source.pk), 409)["code"], "integrity_conflict")
        day.refresh_from_db()
        self.assertEqual(day.fast_id, self.source.pk)

    def test_unschedule_cascades_participant_map_without_participants(self):
        pk = self.post(self.body)["fast_id"]
        participant_map = FastParticipantMap.objects.create(fast_id=pk)
        self.post({"dry_run": True}, undo(pk), 200)
        self.assertTrue(FastParticipantMap.objects.filter(pk=participant_map.pk).exists())
        self.post({}, undo(pk), 200)
        self.assertFalse(Fast.objects.filter(pk=pk).exists())
        self.assertFalse(FastParticipantMap.objects.filter(pk=participant_map.pk).exists())

    def test_blockers_and_existing_devotionals(self):
        fast = self.source
        profile = TestDataFactory.create_profile(user=self.staff, church=self.church)
        profile.fasts.add(fast)
        FastIntention.objects.create(user=self.staff, fast=fast, is_active=False)
        DevotionalSet.objects.create(fast=fast, title="Set")
        PostFastEncouragementEmail.objects.create(fast=fast)
        PostFastEmailDelivery.objects.create(fast=fast, user=self.staff)
        PromoEmail.objects.create(fast=fast, joined_fast=fast)
        PromoEmail.objects.create(joined_fast=fast)
        Prayer.objects.create(church=self.church, fast=fast, title="Test")
        PatristicQuote.objects.create(text="Test").fasts.add(fast)
        Bookmark.objects.create(user=self.staff, content_object=fast)
        FastParticipantMap.objects.create(fast=fast)
        video = TestDataFactory.create_video(category="devotional")
        Devotional.objects.create(day=self.free, video=video)
        result = self.post(self.body)
        self.assertEqual(result["days"][0]["devotionals"], 1)
        self.assertTrue(result["warnings"])
        for pk, expected in [
            (result["fast_id"], {"devotionals": 1}),
            (
                fast.pk,
                {
                    "participants": 1,
                    "intentions": 1,
                    "devotional_sets": 1,
                    "post_fast_emails": 1,
                    "post_fast_deliveries": 1,
                    "promo_emails": 2,
                    "prayers": 1,
                    "patristic_quotes": 1,
                    "bookmarks": 1,
                },
            ),
        ]:
            for dry_run in [True, False]:
                response = self.post({"dry_run": dry_run}, undo(pk), 409)
                self.assertEqual(response["code"], "fast_has_dependents")
                self.assertEqual(response["blockers"], expected)
                self.assertTrue(Fast.objects.filter(pk=pk).exists())
        self.free.refresh_from_db()
        self.assertEqual(self.free.fast_id, result["fast_id"])


class CacheCommitTests(TransactionTestCase):
    def test_list_invalidation_error_is_logged_after_commit(self):
        with (
            patch(
                "hub.views.fast.FastListView.invalidate_cache", side_effect=ConnectionError("list offline")
            ) as invalidate,
            self.assertLogs("django.db.backends.base", level="ERROR") as logs,
        ):
            with transaction.atomic():
                invalidate_after_commit(42)
                invalidate.assert_not_called()
            invalidate.assert_called_once_with(42)
        self.assertIn("list offline", logs.output[0])


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
@override_settings(CACHES=CACHE)
class ConcurrentSchedulingTests(TransactionTestCase):
    def test_readings_request_waits_for_planned_day(self):
        church = Church.objects.create(name="Calendar")
        source = Fast.objects.create(church=church, year=2026, name="A")
        client = APIClient()
        client.force_authenticate(User.objects.create(username="staff", is_staff=True))
        date = "2027-12-31"

        def read():
            try:
                return APIClient().get("/api/readings/", {"date": date})
            finally:
                connections.close_all()

        def race_after_plan(*args):
            nonlocal reader
            plan = plan_days(*args)
            reader = pool.submit(read)
            # Keep the gap before insertion open until PostgreSQL confirms the
            # readings transaction is waiting on the scheduling transaction.
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while monotonic() < deadline and not reader.done():
                    cursor.execute(
                        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                    )
                    if cursor.fetchone()[0]:
                        return plan
                    sleep(0.01)
            self.fail("Readings did not wait for the scheduling transaction")

        reader = None
        with (
            patch.object(Church, "get_default_pk", return_value=church.pk),
            patch("hub.views.readings.get_daily_readings", return_value=[]),
            patch("hub.services.fast_scheduling.plan_days", side_effect=race_after_plan),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            response = client.post(URL, payload(source), format="json")
            self.assertEqual(response.status_code, 201, response.content)
            self.assertEqual(reader.result(timeout=10).status_code, 200)
        self.assertEqual(Day.objects.get(church=church, date=date).fast_id, response.json()["fast_id"])

    def test_same_dates_different_sources(self):
        church = Church.objects.create(name="Calendar")
        staff = User.objects.create(username="staff", is_staff=True)
        sources = [Fast.objects.create(church=church, year=2026, name=name) for name in ("A", "B")]
        barrier = Barrier(2)

        def submit(source):
            try:
                client = APIClient()
                client.force_authenticate(staff)
                barrier.wait(timeout=10)
                response = client.post(URL, {**payload(source), "culmination_feast_date": None}, format="json")
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, loser = sorted(pool.map(submit, sources), key=lambda item: item[0])
        self.assertEqual((winner[0], loser[0]), (201, 409))
        self.assertEqual(loser[1]["code"], "date_belongs_to_fast")
        self.assertEqual(Fast.objects.filter(church=church, year=2027).count(), 1)
        self.assertEqual(Day.objects.filter(church=church).count(), 2)
        self.assertEqual(Day.objects.filter(fast_id=winner[1]["fast_id"]).count(), 2)
