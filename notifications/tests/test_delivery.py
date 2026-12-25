from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from rest_framework.test import APIRequestFactory, force_authenticate

from django.db import connection, close_old_connections
from django.test import TestCase, TransactionTestCase

from notifications import tasks
from notifications.delivery import awake, claim_day, local_now, record_update
from notifications.models import DeviceToken, PushDelivery
from prayers.models import PrayerRequest, PrayerRequestAcceptance
from tests.fixtures.test_data import TestDataFactory as Factory


class DeliveryTests(TestCase):
    def setUp(self):
        self.day = datetime(2026, 3, 8, tzinfo=ZoneInfo('America/Los_Angeles'))
        self.clock = self.enterContext(patch('django.utils.timezone.now'))
        self.at(8)
        self.profile = Factory.create_profile(
            receive_daily_fast_push_notifications=True, receive_prayer_nudge_push_notifications=True,
            receive_weekly_prayer_request_push_notifications=True, receive_encouragement_push_notifications=True,
        )
        self.uid = self.profile.user_id
        self.delay = self.enterContext(patch('notifications.tasks.send_push_notification_task.delay'))

    def at(self, hour, minute=0, days=0):
        self.clock.return_value = (self.day + timedelta(days=days, hours=hour, minutes=minute)).astimezone(timezone.utc)

    def test_zones_dst_and_unknown(self):
        for month, day, pacific, eastern in [(3, 7, 16, 13), (3, 8, 15, 12), (10, 31, 15, 12), (11, 1, 16, 13)]:
            for zone, hour, minute in [
                ('America/Los_Angeles', pacific, 0), ('America/New_York', eastern, 0),
                ('Asia/Yerevan', 4, 0), ('Asia/Kolkata', 2, 30), ('UTC', pacific, 0),
                ('asia/tokyo', 23, 0), ('utc', pacific, 0),
                ('', pacific, 0), (None, pacific, 0), ('bad/zone', pacific, 0),
            ]:
                with self.subTest(zone=zone, month=month, day=day):
                    start = datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)
                    self.assertFalse(awake(local_now(start - timedelta(minutes=1), zone)))
                    self.assertTrue(awake(local_now(start, zone)))
                    self.assertFalse(awake(local_now(start + timedelta(hours=13), zone)))

    def test_windows_and_reentrant_worker(self):
        for offset in (0, 3):
            fast = Factory.create_fast(church=self.profile.church)
            fast.days.create(date=self.day.date() + timedelta(days=offset), church=fast.church)
            if not offset:
                fast.culmination_feast_date = self.day.date()
                fast.save()
            self.profile.fasts.add(fast)
        request = PrayerRequest.objects.create(requester=Factory.create_user(), title='Prayer', status='approved', duration_days=7)
        acceptance = PrayerRequestAcceptance.objects.create(prayer_request=request, user=self.profile.user)
        PrayerRequestAcceptance.objects.filter(pk=acceptance.pk).update(accepted_at=self.day - timedelta(days=3))
        PrayerRequest.objects.create(requester=request.requester, title='Another', status='approved', duration_days=7)
        for task, hour, minute, end, cutoff in [
            (tasks.send_daily_fast_push_notification_task, 8, 0, 10, 0),
            (tasks.send_ongoing_fast_push_notification_task, 8, 0, 10, 0),
            (tasks.send_upcoming_fast_push_notification_task, 8, 0, 10, 0),
            (tasks.send_culmination_feast_push_notification_task, 8, 30, 10, 30),
            (tasks.send_weekly_prayer_request_push_notification_task, 18, 0, 20, 0),
            (tasks.send_prayer_acceptance_nudge_task, 19, 0, 20, 30),
        ]:
            with self.subTest(task=task.name):
                self.delay.reset_mock()
                self.at(hour, minute - 1)
                task()
                self.at(end, cutoff)
                task()
                self.delay.assert_not_called()
                self.at(hour, minute)
                self.delay.side_effect = lambda *args, **kwargs: task() if self.delay.call_count == 1 else None
                task()
                self.at(end, cutoff - 1)
                task()
                self.delay.assert_called_once()
        self.at(18, days=1)
        self.delay.reset_mock()
        tasks.send_weekly_prayer_request_push_notification_task()
        self.delay.assert_not_called()

    def test_local_fast_date_ahead_of_utc(self):
        self.profile.timezone = 'Pacific/Auckland'
        self.profile.save(update_fields=['timezone'])
        self.clock.return_value = datetime(2026, 3, 7, 19, tzinfo=timezone.utc)
        fast = Factory.create_fast(church=self.profile.church)
        fast.days.create(date=self.day.date(), church=fast.church)
        tasks.send_daily_fast_push_notification_task()
        self.delay.assert_called_once()

    def prayer_request(self, status='completed'):
        return PrayerRequest.objects.create(requester=self.profile.user, title='Prayer', status=status, duration_days=7)

    def delete_request(self, prayer):
        from prayers.views import PrayerRequestViewSet

        request = APIRequestFactory().delete('/')
        force_authenticate(request, self.profile.user)
        response = PrayerRequestViewSet.as_view({'delete': 'destroy'})(request, pk=prayer.pk)
        self.assertEqual(response.status_code, 204)

    def test_delete_expired_request_skips_completion(self):
        from events.models import EventType

        EventType.get_or_create_default_types()
        prayer = self.prayer_request('approved')
        self.at(9, days=8)
        self.delete_request(prayer)
        self.assertFalse(PushDelivery.objects.exists())

    @patch('notifications.utils.PushClient')
    def test_deletion_cancels_pending_and_queued_updates(self, client):
        DeviceToken.objects.create(user=self.profile.user, token='ExponentPushToken[deleted]', device_type='ios')
        for delete in (self.delete_request, lambda p: PrayerRequest.objects.filter(pk=p.pk).update(status='deleted'),
                       lambda p: p.delete()):
            prayer = self.prayer_request()
            self.at(21)
            for event in (None, 10):
                record_update(prayer.pk, [self.uid], event)
            keys = list(PushDelivery.objects.filter(pending=True).values_list('occasion', flat=True))
            self.assertEqual(len(keys), 2)
            delete(prayer)
            if delete == self.delete_request:
                self.assertFalse(PushDelivery.objects.filter(pending=True).exists())
            self.at(8, days=1)
            for key in keys:
                tasks.send_prayer_update_task(key, [self.uid])
            self.assertFalse(PushDelivery.objects.filter(pending=True).exists())
        client.return_value.publish.assert_not_called()

    @patch('notifications.utils.PushClient')
    def test_held_events_replay_cancel_cleanup_and_delete(self, client):
        request_id = self.prayer_request().pk
        DeviceToken.objects.create(user=self.profile.user, token='ExponentPushToken[held]', device_type='ios')
        send = client.return_value.publish
        send.return_value = {'status': 'ok'}
        self.at(21)
        with self.captureOnCommitCallbacks(execute=True):
            for event in (None, None, 10, 10, 11):
                record_update(request_id, [self.uid], event)
        self.assertEqual(PushDelivery.objects.filter(pending=True).count(), 3)
        self.at(7, 59, 1)
        tasks.maintain_push_deliveries_task()
        send.assert_not_called()
        self.at(8, days=1)
        tasks.maintain_push_deliveries_task()
        tasks.maintain_push_deliveries_task()
        self.assertEqual(send.call_count, 3)
        self.at(22, days=1)
        second_id = self.prayer_request().pk
        for event in (None, 12):
            record_update(second_id, [self.uid], event)
        for value in (False, True):
            self.profile.receive_prayer_updates_push_notifications = value
            self.profile.save(update_fields=['receive_prayer_updates_push_notifications'])
        self.at(8, days=2)
        tasks.maintain_push_deliveries_task()
        self.assertEqual(send.call_count, 3)
        self.at(22, days=31)
        tasks.maintain_push_deliveries_task()
        self.assertEqual(PushDelivery.objects.count(), 2)
        record_update(self.prayer_request().pk, [self.uid])
        self.profile.user.delete()
        self.assertFalse(PushDelivery.objects.exists())

    def test_tokyo_nudge_windows(self):
        from bahk.celery import app
        from notifications.delivery import audience

        self.profile.timezone = 'asia/tokyo'
        self.profile.save(update_fields=['timezone'])
        for hour, name, window in (
            (9, 'fast-nonjoin', 'nudge_nonjoin'),
            (10, 'inactive-fast-member', 'nudge_inactive'),
            (11, 'activity-feed', 'nudge_activity_feed'),
        ):
            schedule = app.conf.beat_schedule[f'send-{name}-nudge-daily']['schedule']
            self.assertEqual(schedule.hour, set(range(24)))
            self.assertEqual(schedule.minute, {0, 15, 30, 45})
            start = datetime(2026, 3, 8, hour - 9, tzinfo=timezone.utc)
            for minute in (-1, 0, 45, 60):
                groups = audience('encouragement', start + timedelta(minutes=minute), window=window)
                self.assertEqual(self.uid in groups.get(self.day.date(), {}), 0 <= minute < 60)

    def test_legacy_cooldown_blocks_only_reengagement_until_expiry(self):
        from django.core.cache import cache

        key = f'bahk:reengagement_nudge:{self.uid}'
        self.addCleanup(cache.delete, key)
        cache.set(key, True, timeout=60)
        for kind in ('nudge_inactive', 'nudge_activity_feed'):
            tasks.queue_encouragement(kind, [self.uid], self.clock.return_value, 'test', 'activity')
        self.delay.assert_not_called()
        self.assertFalse(PushDelivery.objects.exists())
        tasks.queue_encouragement('nudge_nonjoin', [self.uid], self.clock.return_value, 'test', 'activity')
        self.delay.assert_called_once()
        cache.delete(key)
        self.at(11, days=1)
        tasks.queue_encouragement('nudge_activity_feed', [self.uid], self.clock.return_value, 'test', 'activity')
        self.assertEqual(self.delay.call_count, 2)

    def test_encouragement_limits(self):
        def send(kind, day, hour=12):
            self.at(hour, days=day)
            tasks.queue_encouragement(kind, [self.uid], self.clock.return_value, 'test', 'activity')

        send('nudge_nonjoin', 0, 7)
        send('nudge_inactive', 0)
        send('fast_milestone', 0)
        send('nudge_activity_feed', 1)
        self.assertEqual(self.delay.call_count, 1)
        send('fast_milestone', 1)
        send('nudge_nonjoin', 2)
        send('fast_milestone', 3)
        send('nudge_activity_feed', 7, 11)
        self.assertEqual(self.delay.call_count, 3)
        send('nudge_activity_feed', 7)
        self.assertEqual(self.delay.call_count, 4)

    @patch('notifications.utils.PushClient')
    def test_two_phones_and_night_sender_guard(self, client):
        for i in range(2):
            DeviceToken.objects.create(user=self.profile.user, device_type='ios', token=f'ExponentPushToken[phone{i}]')
        publish = client.return_value.publish
        publish.return_value = {'status': 'ok'}
        self.at(21)
        tasks.send_push_notification_task('test', {}, [self.uid], 'daily_fast')
        publish.assert_not_called()
        tasks.send_push_notification_task('test', {}, [self.uid], 'manual')
        self.assertEqual(publish.call_count, 2)
        self.at(8)
        tasks.send_push_notification_task('test', {}, [self.uid], 'daily_fast')
        self.assertEqual(publish.call_count, 4)

    def test_code_without_this_table_can_still_delete_accounts(self):
        """Older code cannot cascade to these rows, so the database must not object."""
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, PushDelivery._meta.db_table)
        self.assertFalse([name for name, c in constraints.items() if c['foreign_key']])

    def queue_daily(self):
        """Queue today's push for one person with two phones, and return the worker's job."""
        fast = Factory.create_fast(church=self.profile.church)
        fast.days.create(date=self.day.date(), church=fast.church)
        for i in range(2):
            DeviceToken.objects.create(user=self.profile.user, device_type='ios', token=f'ExponentPushToken[q{i}]')
        tasks.send_daily_fast_push_notification_task()
        return self.delay.call_args

    @patch('notifications.utils.PushClient')
    def test_repeated_job_sends_once_to_each_phone(self, client):
        client.return_value.publish.return_value = {'status': 'ok'}
        job = self.queue_daily()
        for _ in range(2):
            tasks.send_push_notification_task(*job.args, **job.kwargs)
        self.assertEqual(client.return_value.publish.call_count, 2)

    @patch('notifications.utils.PushClient')
    def test_backlogged_job_is_dropped(self, client):
        client.return_value.publish.return_value = {'status': 'ok'}
        job = self.queue_daily()
        for hour, days in ((9, 0), (8, 1)):
            self.at(hour, 1, days)
            tasks.send_push_notification_task(*job.args, **job.kwargs)
        client.return_value.publish.assert_not_called()

    @patch('notifications.utils.PushClient')
    def test_job_accepted_despite_a_queue_error_cannot_send_twice(self, client):
        client.return_value.publish.return_value = {'status': 'ok'}
        self.delay.side_effect = OSError('no reply from the queue')
        with self.assertLogs('notifications.tasks', level='ERROR'), self.assertRaises(RuntimeError):
            self.queue_daily()
        self.delay.side_effect = None
        self.at(8, 15)
        tasks.send_daily_fast_push_notification_task()
        self.assertEqual(self.delay.call_count, 2)
        for job in self.delay.call_args_list:
            tasks.send_push_notification_task(*job.args, **job.kwargs)
        self.assertEqual(client.return_value.publish.call_count, 2)

    @patch('notifications.utils.PushClient')
    def test_queue_error_after_the_worker_sent_keeps_the_record(self, client):
        client.return_value.publish.return_value = {'status': 'ok'}

        def send_then_fail(*args, **kwargs):
            tasks.send_push_notification_task(*args, **kwargs)
            raise OSError('no reply from the queue')

        self.delay.side_effect = send_then_fail
        with self.assertLogs('notifications.tasks', level='ERROR'), self.assertRaises(RuntimeError):
            self.queue_daily()
        self.delay.side_effect = None
        self.at(8, 15)
        tasks.send_daily_fast_push_notification_task()
        self.delay.assert_called_once()
        self.assertEqual(client.return_value.publish.call_count, 2)

    @patch('notifications.utils.PushClient')
    def test_prayer_setting_and_maintenance_leave_a_queued_fast_push_alone(self, client):
        client.return_value.publish.return_value = {'status': 'ok'}
        job = self.queue_daily()
        self.profile.receive_prayer_updates_push_notifications = False
        self.profile.save(update_fields=['receive_prayer_updates_push_notifications'])
        with patch('notifications.tasks.send_prayer_update_task.delay') as queue:
            tasks.maintain_push_deliveries_task()
            queue.assert_not_called()
        tasks.send_push_notification_task(*job.args, **job.kwargs)
        self.assertEqual(client.return_value.publish.call_count, 2)

    @patch('notifications.tasks.send_prayer_update_task.delay')
    def test_failed_publication_cannot_undo_opt_out(self, queue):
        request_id = self.prayer_request().pk
        def cancel(**kwargs):
            for value in (False, True):
                self.profile.receive_prayer_updates_push_notifications = value
                self.profile.save(update_fields=['receive_prayer_updates_push_notifications'])
            raise OSError('queue unavailable')

        queue.side_effect = cancel
        with self.assertLogs('notifications.tasks', level='ERROR'), self.captureOnCommitCallbacks(execute=True):
            record_update(request_id, [self.uid], 19)
        queue.side_effect = None
        tasks.maintain_push_deliveries_task()
        queue.assert_called_once()
        self.assertFalse(PushDelivery.objects.get().pending)

    @patch('notifications.tasks.send_prayer_update_task.delay')
    def test_failed_update_retries_and_replay_stays_suppressed(self, queue):
        request_id = self.prayer_request().pk
        queue.side_effect = OSError('queue unavailable')
        with self.assertLogs('notifications.tasks', level='ERROR'), self.captureOnCommitCallbacks(execute=True):
            record_update(request_id, [self.uid], 19)
        self.assertTrue(PushDelivery.objects.get().pending)
        queue.side_effect = None
        tasks.maintain_push_deliveries_task()
        DeviceToken.objects.create(user=self.profile.user, token='ExponentPushToken[retry]', device_type='ios')
        with patch('notifications.utils.PushClient') as client:
            client.return_value.publish.return_value = {'status': 'ok'}
            for _ in range(2):
                tasks.send_prayer_update_task(**queue.call_args.kwargs)
            client.return_value.publish.assert_called_once()
        with self.captureOnCommitCallbacks(execute=True):
            record_update(request_id, [self.uid], 19)
        self.assertEqual(queue.call_count, 2)
        self.assertFalse(PushDelivery.objects.get().pending)

    @patch('notifications.utils.PushClient')
    def test_delayed_prayer_worker_holds_both_events_until_morning(self, client):
        request_id = self.prayer_request().pk
        for phone in (1, 2):
            DeviceToken.objects.create(user=self.profile.user, token=f'ExponentPushToken[{phone}]', device_type='ios')
        publish = client.return_value.publish
        publish.return_value = {'status': 'ok'}
        self.at(20, 59)
        with patch('notifications.tasks.send_prayer_update_task.delay') as queue, self.captureOnCommitCallbacks(execute=True):
            record_update(request_id, [self.uid])
            record_update(request_id, [self.uid], 10)
        self.assertEqual(queue.call_count, 2)
        self.at(21, 1)
        for call in queue.call_args_list:
            tasks.send_prayer_update_task(**call.kwargs)
        publish.assert_not_called()
        self.assertEqual(PushDelivery.objects.filter(pending=True).count(), 2)
        self.at(8, days=1)
        tasks.maintain_push_deliveries_task()
        for call in queue.call_args_list:
            tasks.send_prayer_update_task(**call.kwargs)
        self.assertEqual(publish.call_count, 4)
        self.assertFalse(PushDelivery.objects.filter(pending=True).exists())

    def test_failed_group_preserves_only_published_claims(self):
        from events.models import UserActivityFeed

        self.at(11)
        for count in (5, 6, 7):
            profile = Factory.create_profile(receive_encouragement_push_notifications=True)
            for _ in range(count):
                UserActivityFeed.objects.create(user=profile.user, activity_type='event', title='Update')
        self.delay.side_effect = [None, OSError('queue unavailable')]
        with self.assertRaises(OSError):
            tasks.send_activity_feed_nudge_task()
        sent = self.delay.call_args_list[0].kwargs['user_ids']
        self.assertEqual(PushDelivery.objects.get().user_id, sent[0])
        self.delay.reset_mock()
        self.delay.side_effect = None
        tasks.send_activity_feed_nudge_task()
        self.assertEqual(self.delay.call_count, 2)
        self.assertEqual(PushDelivery.objects.count(), 3)
        for call in self.delay.call_args_list:
            self.assertNotIn(sent[0], call.kwargs['user_ids'])


@skipUnless(connection.vendor == 'postgresql', 'Concurrent writers require PostgreSQL')
class ConcurrentClaimTests(TransactionTestCase):
    def test_two_connections_claim_the_same_occasion(self):
        uid = Factory.create_user().pk
        now = datetime(2026, 1, 12, 16, tzinfo=timezone.utc)
        barrier = Barrier(2)

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return claim_day('daily_fast', now.date(), [uid], now)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            winners = [future.result(timeout=20) for future in futures]
        self.assertCountEqual(winners, [{}, {uid: PushDelivery.objects.get().pk}])
