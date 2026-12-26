from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.utils import timezone as django_timezone
from rest_framework.test import APITestCase

from events.models import EventType, UserActivityFeed
from notifications.tasks import send_prayer_acceptance_nudge_task
from prayers.models import PrayerRequest, PrayerRequestAcceptance, PrayerRequestPrayerLog
from prayers.tasks import check_expired_prayer_requests_task
from tests.fixtures.test_data import TestDataFactory


class PrayerPushTests(APITestCase):
    def setUp(self):
        self.sender = TestDataFactory.create_user(username='sender')
        TestDataFactory.create_profile(user=self.sender, name='Private Sender')
        self.recipient = TestDataFactory.create_user(username='recipient')
        TestDataFactory.create_profile(user=self.recipient, receive_prayer_nudge_push_notifications=True)
        self.request = PrayerRequest.objects.create(
            requester=self.sender, title='Private {title}', description='Private details', status='approved',
        )
        self.acceptance = PrayerRequestAcceptance.objects.create(prayer_request=self.request, user=self.recipient)
        self.screen = f'prayer-request/{self.request.pk}'

    @patch('notifications.tasks.send_push_notification')
    def test_completion_and_thanks_keep_personal_details_in_feed(self, delay):
        self.enterContext(patch('django.utils.timezone.now', return_value=datetime(2026, 1, 15, 18, tzinfo=timezone.utc)))
        from notifications.models import DeviceToken

        for user in (self.sender, self.recipient):
            DeviceToken.objects.create(user=user, token=f'ExponentPushToken[{user.pk}]', device_type='ios')
        EventType.get_or_create_default_types()
        PrayerRequest.objects.filter(pk=self.request.pk).update(
            expiration_date=django_timezone.now() - timedelta(minutes=1),
        )
        with self.captureOnCommitCallbacks(execute=True):
            check_expired_prayer_requests_task()
        delay.assert_called_once()
        self.assertEqual(delay.call_args.kwargs['message'],
                         'Your prayer request has completed. Open the app to thank those who prayed for you.')
        self.assertEqual(delay.call_args.kwargs['data'], {'screen': self.screen})
        completed = UserActivityFeed.objects.get(user=self.sender, activity_type='prayer_request_completed')
        self.assertIn(self.request.title, completed.description)

        delay.reset_mock()
        self.client.force_authenticate(self.sender)
        message = 'Private thank-you text'
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'/api/prayer-requests/{self.request.pk}/send-thanks/',
                                    {'message': message}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.kwargs['message'], '🙏 Someone you prayed for sent you a thank-you.')
        self.assertEqual(delay.call_args.kwargs['data'], {'screen': self.screen, 'prayer_request_id': self.request.pk})
        thanks = UserActivityFeed.objects.get(user=self.recipient, activity_type='prayer_request_thanks')
        self.assertEqual(thanks.title, 'Thank you from Private Sender')
        self.assertEqual(thanks.description, message)

    @patch('notifications.tasks.send_push_notification_task.delay')
    def test_evening_nudge_respects_pacific_acceptance_and_utc_prayer_cutoffs(self, delay):
        for month in (1, 7):
            evening = datetime(2026, month, 15, 19, tzinfo=ZoneInfo('America/Los_Angeles'))
            with self.subTest(month=month), patch('django.utils.timezone.now', return_value=evening.astimezone(timezone.utc)):
                delay.reset_mock()
                PrayerRequest.objects.filter(pk=self.request.pk).update(expiration_date=evening + timedelta(days=1))
                acceptance = PrayerRequestAcceptance.objects.filter(pk=self.acceptance.pk)
                acceptance.update(accepted_at=evening - timedelta(days=1))
                send_prayer_acceptance_nudge_task()
                delay.assert_not_called()

                acceptance.update(accepted_at=evening - timedelta(days=2))
                utc_today = evening.astimezone(timezone.utc).date()
                log = PrayerRequestPrayerLog.objects.create(
                    prayer_request=self.request, user=self.recipient, prayed_on_date=utc_today - timedelta(days=2),
                )
                send_prayer_acceptance_nudge_task()
                delay.assert_not_called()
                log.prayed_on_date = utc_today - timedelta(days=3)
                log.save(update_fields=['prayed_on_date'])
                send_prayer_acceptance_nudge_task()
                delay.assert_called_once()
                self.assertEqual(delay.call_args.kwargs['message'],
                                 'A prayer request you accepted is waiting for your prayer today.')
                self.assertEqual(delay.call_args.kwargs['data'], {'screen': self.screen})
                log.delete()
