from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from events.models import Event, EventType, UserActivityFeed
from events.signals import track_fast_participant_milestone
from hub.models import Profile
from notifications import tasks
from notifications.models import DeviceToken, PushDelivery
from notifications.utils import send_push_notification
from prayers.models import PrayerRequest, PrayerRequestAcceptance
from prayers.tasks import check_expired_prayer_requests_task
from tests.fixtures.test_data import TestDataFactory


class PushSwitchTests(APITestCase):
    def setUp(self):
        self.clock = self.enterContext(patch('django.utils.timezone.now', return_value=datetime(2026, 1, 15, 18, tzinfo=tz.utc)))
        EventType.get_or_create_default_types()
        self.fast = TestDataFactory.create_fast()
        self.fast.has_day_zero = False
        self.fast.save()
        for days in (1, 0):
            self.fast.days.create(date=timezone.now().date() - timedelta(days=days), church=self.fast.church)
        self.member = TestDataFactory.create_profile(church=self.fast.church)
        self.other = TestDataFactory.create_profile(church=self.fast.church)
        for profile in (self.member, self.other):
            DeviceToken.objects.create(user=profile.user, device_type='ios', token=f'ExponentPushToken[{profile.pk}]')
        client = self.enterContext(patch('notifications.utils.PushClient'))
        self.publish = client.return_value.publish
        self.publish.return_value = {'status': 'ok'}

    def switches(self, name, enabled):
        fields = {field.name: not enabled for field in Profile._meta.fields
                  if field.name.endswith('_push_notifications')}
        fields[f'receive_{name}_push_notifications'] = enabled
        Profile.objects.filter(pk__in=[self.member.pk, self.other.pk]).update(**fields)

    def check_nudge(self, task, name='encouragement'):
        self.switches(name, False)
        task()
        self.publish.assert_not_called()
        self.assertFalse(PushDelivery.objects.exists())
        self.switches(name, True)
        task()
        self.publish.assert_called_once()
        self.assertEqual(PushDelivery.objects.count(), 1)
        task()
        self.publish.assert_called_once()

    def test_join(self):
        self.clock.return_value -= timedelta(hours=1)
        self.other.fasts.add(self.fast)
        self.switches('encouragement', False)
        tasks.send_fast_nonjoin_nudge_task()
        self.publish.assert_not_called()
        self.switches('encouragement', True)
        tasks.send_fast_nonjoin_nudge_task()
        self.publish.assert_called_once()

    def test_inactive_waits_until_first_fasting_day(self):
        self.fast.has_day_zero = True
        self.fast.save(update_fields=['has_day_zero'])
        self.member.fasts.add(self.fast)
        self.switches('encouragement', True)
        self.clock.return_value -= timedelta(days=1)
        tasks.send_inactive_fast_member_nudge_task()
        self.publish.assert_not_called()
        self.clock.return_value += timedelta(days=1)
        tasks.send_inactive_fast_member_nudge_task()
        self.publish.assert_called_once()

    def test_join_counts_from_first_fasting_date_after_gap(self):
        self.fast.has_day_zero = True
        self.fast.save(update_fields=['has_day_zero'])
        self.clock.return_value -= timedelta(hours=1)
        self.fast.days.create(date=timezone.now().date() - timedelta(days=3), church=self.fast.church)
        self.other.fasts.add(self.fast)
        self.switches('encouragement', True)
        self.clock.return_value -= timedelta(days=1)
        tasks.send_fast_nonjoin_nudge_task()
        self.publish.assert_not_called()
        self.clock.return_value += timedelta(days=1)
        tasks.send_fast_nonjoin_nudge_task()
        self.publish.assert_called_once()

    def test_inactive(self):
        self.member.fasts.add(self.fast)
        self.check_nudge(tasks.send_inactive_fast_member_nudge_task)

    def test_activity(self):
        self.clock.return_value += timedelta(hours=1)
        for _ in range(5):
            UserActivityFeed.objects.create(user=self.member.user, activity_type='event', title='Update')
        self.check_nudge(tasks.send_activity_feed_nudge_task)

    def test_milestone(self):
        self.member.fasts.add(self.fast)
        for enabled, count in ((False, 100), (True, 250)):
            self.switches('encouragement', enabled)
            self.assertTrue(track_fast_participant_milestone(self.fast, count))
            self.assertEqual(self.publish.call_count, int(enabled))

    def prayer(self):
        request = PrayerRequest.objects.create(requester=self.other.user, title='Request', status='approved')
        acceptance = PrayerRequestAcceptance.objects.create(prayer_request=request, user=self.member.user)
        PrayerRequestAcceptance.objects.filter(pk=acceptance.pk).update(accepted_at=timezone.now() - timedelta(days=3))
        return request

    def test_prayer_nudge(self):
        self.prayer()
        self.clock.return_value += timedelta(hours=9)
        self.check_nudge(tasks.send_prayer_acceptance_nudge_task, 'prayer_nudge')

    def check_updates(self, enabled):
        self.switches('prayer_updates', enabled)
        request = self.prayer()
        PrayerRequest.objects.filter(pk=request.pk).update(expiration_date=timezone.now() - timedelta(minutes=1))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(check_expired_prayer_requests_task()['completed_count'], 1)
        self.assertEqual(self.publish.call_count, int(enabled))
        self.assertTrue(UserActivityFeed.objects.filter(user=self.other.user, activity_type='prayer_request_completed').exists())
        self.client.force_authenticate(self.other.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'/api/prayer-requests/{request.pk}/send-thanks/', {'message': 'Thanks!'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data, {'detail': 'Thank you message sent to 1 people.', 'recipient_count': 1})
        self.assertTrue(Event.objects.filter(event_type__code=EventType.PRAYER_REQUEST_THANKS_SENT).exists())
        self.assertTrue(UserActivityFeed.objects.filter(user=self.member.user, activity_type='prayer_request_thanks').exists())
        self.assertEqual(self.publish.call_count, 2 * int(enabled))

    def test_updates_on(self):
        self.check_updates(True)

    def test_updates_off(self):
        self.check_updates(False)

    def test_revocation_after_queueing(self):
        for name in ('encouragement', 'prayer_nudge', 'prayer_updates'):
            with self.subTest(name=name):
                self.switches(name, True)
                queued = tasks.send_push_notification_task.s('body', user_ids=[self.member.user_id], notification_type=name)
                self.switches(name, False)
                self.assertEqual(queued()['sent'], 0)
        self.publish.assert_not_called()

    def test_bulk_pushes_flush_each_hundred_active_users(self):
        User = get_user_model()
        users = User.objects.bulk_create([User(username=f'bulk{i}') for i in range(101)])
        ids = [user.pk for user in users]
        for name, kind in (('encouragement', 'fast_milestone'), ('prayer_updates', 'prayer_thanks')):
            with self.subTest(name=name), patch('notifications.tasks.send_push_notification') as send:
                send.side_effect = [
                    dict(sent=size, success=True, skipped=0, failed=0, circuit_open=False,
                         invalid_tokens=[], errors=[], transport_errors=[], transport_errors_omitted=0)
                    for size in (100, 1)
                ]
                result = tasks.send_push_notification_task(
                    'body', user_ids=ids + ids[:1], notification_type=name, kind=kind,
                )
                batches = [call.kwargs['users'] for call in send.call_args_list]
                self.assertEqual([len(batch) for batch in batches], [100, 1])
                self.assertCountEqual([user.pk for batch in batches for user in batch], ids)
                for call in send.call_args_list:
                    self.assertEqual(call.kwargs['notification_type'], name)
                    self.assertEqual(call.kwargs['kind'], kind)
                self.assertEqual(result['sent'], 101)

    def test_untyped_legacy_user_task_is_dropped(self):
        with self.assertLogs('notifications.tasks', level='ERROR'):
            tasks.send_push_notification_to_users_task('body', user_ids=[self.member.user_id], kind='admin_manual')
        self.publish.assert_not_called()

    def test_missing_or_unknown_type_fails_closed(self):
        for value in (None, 'private-type'):
            with self.subTest(value=value), self.assertLogs('notifications.utils', level='ERROR') as logs:
                result = send_push_notification('private-message', users=[self.member.user],
                                                notification_type=value, kind='test')
                self.assertEqual(result['sent'], 0)
                self.assertFalse(result['success'])
                self.assertTrue(result['errors'])
                self.assertEqual(set(result), {'sent', 'failed', 'skipped', 'success', 'errors', 'invalid_tokens',
                                               'transport_errors', 'transport_errors_omitted', 'circuit_open'})
            self.assertNotIn('private', str(logs.output))
        self.publish.assert_not_called()
