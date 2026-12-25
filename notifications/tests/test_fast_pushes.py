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


@patch('notifications.tasks.send_push_notification_task.delay')
class FastReminderTests(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def fast(self, name, offsets=(0,)):
        fast = TestDataFactory.create_fast(name=name)
        for offset in offsets:
            fast.days.create(date=self.now.date() + timedelta(days=offset), church=fast.church)
        return fast

    def join(self, *fasts, weekly=False, ongoing=True):
        profile = TestDataFactory.create_profile(
            church=fasts[0].church, include_weekly_fasts_in_notifications=weekly,
            receive_ongoing_fast_push_notifications=ongoing,
        )
        profile.fasts.add(*fasts)
        return profile.user_id

    def upcoming(self, days_before=3):
        with patch('notifications.tasks.timezone.now', return_value=self.now - timedelta(days=days_before)):
            tasks.send_upcoming_fast_push_notification_task()

    def test_only_three_days_before_first_day(self, delay):
        fast = self.fast('Lent', reversed(range(40)))
        self.join(fast)
        for days_before in (4, 3, 2, 0, -14):
            with self.subTest(days_before=days_before):
                delay.reset_mock()
                self.upcoming(days_before)
                self.assertEqual(delay.call_count, int(days_before == 3))

    def test_weekly_recurrence_is_not_a_new_start(self, delay):
        self.join(self.fast('Friday Fasts', (-7, 0)), weekly=True)
        self.upcoming()
        delay.assert_not_called()

    def assert_groups(self, delay, expected):
        self.assertEqual(delay.call_count, len(expected))
        calls = {call.args[1]['fast_id']: call.args for call in delay.call_args_list}
        for fast, users in expected.items():
            message, data, user_ids, kind = calls[fast.pk]
            self.assertCountEqual(user_ids, users)
            self.assertEqual(data['screen'], f'fast/{fast.pk}')
            self.assertEqual(data['fast_name'], fast.name)
            self.assertIn(fast.name, message)

    def check_weekly_overlap(self, delay, weekly, longer):
        expected = {
            longer: [self.join(longer), self.join(weekly, longer), self.join(weekly, longer, weekly=True)],
            weekly: [self.join(weekly, weekly=True)],
        }
        self.join(weekly)
        for run in (self.upcoming, tasks.send_ongoing_fast_push_notification_task):
            with self.subTest(run=run):
                delay.reset_mock()
                run()
                self.assert_groups(delay, expected)

    def test_weekly_lower_id(self, delay):
        self.check_weekly_overlap(delay, self.fast('wEDnesday Fasts'), self.fast('Lent', (0, 1)))

    def test_weekly_higher_id(self, delay):
        longer = self.fast('Lent', (0, 1))
        self.check_weekly_overlap(delay, self.fast('Friday Fasts'), longer)

    def test_each_fast_has_its_own_devotional_and_lower_id_wins_ties(self, delay):
        from hub.models import Devotional

        first, second = self.fast('Lent'), self.fast('Advent')
        for fast, title in ((first, 'Mercy'), (second, 'Hope')):
            Devotional.objects.create(day=fast.days.get(), video=TestDataFactory.create_video(title=title))
        both = self.join(second, first)
        other = self.join(second)
        tasks.send_ongoing_fast_push_notification_task()
        self.assertEqual(delay.call_count, 2)
        calls = {call.args[1]['fast_id']: call.args for call in delay.call_args_list}
        for fast, user, title in ((first, both, 'Mercy'), (second, other, 'Hope')):
            self.assertEqual(calls[fast.pk][2], [user])
            self.assertIn(title, calls[fast.pk][0])

    def test_feast_respects_ongoing_preference(self, delay):
        fast = self.fast('Lent')
        fast.culmination_feast_date = self.now.date()
        fast.save()
        enabled = self.join(fast)
        self.join(fast, ongoing=False)
        tasks.send_culmination_feast_push_notification_task()
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[2:], ([enabled], 'culmination_feast'))

    def test_queries_do_not_grow_with_membership(self, delay):
        fast = self.fast('Lent')
        for _ in range(10):
            self.join(fast)
        with self.assertNumQueries(2):
            self.upcoming()
        with self.assertNumQueries(3):
            tasks.send_ongoing_fast_push_notification_task()

    def test_queue_failure_surfaces_after_other_groups_run_once(self, delay):
        fasts = [self.fast(name) for name in ('Advent', 'Lent', 'Nineveh')]
        for fast in fasts:
            self.join(fast)
            fast.culmination_feast_date = self.now.date()
            fast.save()
        for run in (self.upcoming, tasks.send_ongoing_fast_push_notification_task,
                    tasks.send_culmination_feast_push_notification_task):
            with self.subTest(run=run):
                delay.reset_mock()
                delay.side_effect = [None, OSError('broker unavailable'), None]
                with self.assertLogs('notifications.tasks', level='ERROR'), self.assertRaises(RuntimeError):
                    run()
                self.assertCountEqual([c.args[1]['fast_id'] for c in delay.call_args_list], [f.pk for f in fasts])
