from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from notifications import tasks
from notifications.utils import notification_destination
from tests.fixtures.test_data import TestDataFactory


class FastPushTests(TestCase):
    @patch('notifications.tasks.send_push_notification_task.delay')
    def test_fast_links_preserve_legacy_fields_and_destination(self, delay):
        today = timezone.now().date()
        fast = TestDataFactory.create_fast(name='Great Lent')
        fast.culmination_feast = 'Easter'
        fast.culmination_feast_date = today
        fast.save()
        for offset in (0, 3):
            fast.days.add(TestDataFactory.create_day(date=today + timedelta(days=offset), church=fast.church))
        profile = TestDataFactory.create_profile(church=fast.church)
        profile.fasts.add(fast)

        for task in (
            tasks.send_upcoming_fast_push_notification_task,
            tasks.send_ongoing_fast_push_notification_task,
            tasks.send_daily_fast_push_notification_task,
            tasks.send_culmination_feast_push_notification_task,
        ):
            with self.subTest(task=task.name):
                delay.reset_mock()
                task()
                delay.assert_called_once()
                data = delay.call_args.args[1]
                self.assertEqual(data['screen'], f'fast/{fast.pk}')
                self.assertEqual(data['fast_id'], fast.pk)
                self.assertEqual(data['fast_name'], fast.name)
                self.assertEqual(notification_destination(data), 'fast')
                if task is tasks.send_culmination_feast_push_notification_task:
                    self.assertEqual(data['culmination_feast'], 'Easter')
