from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from notifications import tasks
from notifications.utils import notification_destination
from tests.fixtures.test_data import TestDataFactory


class MorningTestCase(TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 15, 17, tzinfo=tz.utc)
        self.enterContext(patch('django.utils.timezone.now', return_value=self.now))


class FastPushTests(MorningTestCase):
    @patch('notifications.tasks.send_push_notification_task.delay')
    def test_fast_links_preserve_legacy_fields_and_destination(self, delay):
        today = timezone.now().date()
        fast = TestDataFactory.create_fast(name='Great Lent')
        fast.culmination_feast = 'Easter'
        fast.culmination_feast_date = today
        fast.save()
        for offset in (0, 3):
            fast.days.add(TestDataFactory.create_day(date=today + timedelta(days=offset), church=fast.church))
        profile = TestDataFactory.create_profile(church=fast.church, receive_daily_fast_push_notifications=True)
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
class FastReminderTests(MorningTestCase):

    def fast(self, name, offsets=(0,), church=None):
        fast = TestDataFactory.create_fast(name=name, church=church)
        for offset in offsets:
            fast.days.create(date=self.now.date() + timedelta(days=offset), church=fast.church)
        return fast

    def join(self, *fasts, weekly=False, ongoing=True):
        profile = TestDataFactory.create_profile(
            church=fasts[0].church, include_weekly_fasts_in_notifications=weekly,
            receive_ongoing_fast_push_notifications=ongoing, receive_daily_fast_push_notifications=True,
        )
        profile.fasts.add(*fasts)
        return profile.user_id

    def upcoming(self, days_before=3):
        with patch('notifications.tasks.timezone.now', return_value=self.now - timedelta(days=days_before)):
            tasks.send_upcoming_fast_push_notification_task()

    def lent(self, offsets=(1, 0)):
        self.now = datetime(2027, 2, 7, 17, tzinfo=tz.utc)
        self.enterContext(patch('django.utils.timezone.now', return_value=self.now))
        fast = self.fast('Great Lent', offsets)
        fast.has_day_zero = True
        fast.save(update_fields=['has_day_zero'])
        return fast

    def test_fasting_pushes_begin_on_monday(self, delay):
        fast = self.lent()
        user = self.join(fast)
        for daily, task in ((True, tasks.send_daily_fast_push_notification_task),
                            (False, tasks.send_ongoing_fast_push_notification_task)):
            delay.reset_mock()
            task()
            delay.assert_not_called()
            with patch('django.utils.timezone.now', return_value=self.now + timedelta(days=1)):
                task()
            self.assert_groups(delay, {fast: [user]}, daily=daily)

    def test_day_zero_devotional_still_sends(self, delay):
        fast = self.lent()
        self.join(fast)
        fast.days.get(date=self.now.date()).devotionals.create(video=TestDataFactory.create_video('Mercy'))
        tasks.send_daily_fast_push_notification_task()
        tasks.send_ongoing_fast_push_notification_task()
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[0], 'Mercy. Tap to listen.')

    def test_day_zero_does_not_displace_weekly_fast(self, delay):
        fast = self.lent()
        weekly = self.fast('Friday Fasts', church=fast.church)
        user = self.join(fast, weekly, weekly=True)
        self.join(fast, weekly)
        tasks.send_daily_fast_push_notification_task()
        self.assert_groups(delay, {weekly: [user]}, daily=True)
        delay.reset_mock()
        tasks.send_ongoing_fast_push_notification_task()
        self.assert_groups(delay, {weekly: [user]})

    def test_other_church_day_zero_devotional_does_not_displace_weekly_fast(self, delay):
        fast = self.lent()
        other_day = fast.days.create(date=self.now.date(), church=TestDataFactory.create_church())
        other_day.devotionals.create(video=TestDataFactory.create_video('Mercy'))
        weekly = self.fast('Friday Fasts', church=fast.church)
        user = self.join(fast, weekly, weekly=True)
        self.join(fast)

        tasks.send_ongoing_fast_push_notification_task()
        self.assert_groups(delay, {weekly: [user]})

    def test_lent_upcoming_only_once_on_february_5(self, delay):
        fast = self.lent()
        user = self.join(fast)
        self.upcoming(3)
        delay.assert_not_called()
        self.upcoming(2)
        self.assert_groups(delay, {fast: [user]})
        self.upcoming(2)
        self.upcoming(1)
        delay.assert_called_once()

    def test_upcoming_uses_second_distinct_date_even_after_gap(self, delay):
        self.join(self.lent((0, 0, 3)))
        self.upcoming(3)
        self.upcoming(2)
        delay.assert_not_called()
        self.upcoming(0)
        delay.assert_called_once()

    def test_other_church_day_does_not_move_first_fasting_day(self, delay):
        fast = self.lent((0, 2))
        fast.days.create(date=self.now.date() + timedelta(days=1), church=TestDataFactory.create_church())
        user = self.join(fast)
        self.upcoming(2)
        delay.assert_not_called()
        self.upcoming(1)
        self.assert_groups(delay, {fast: [user]})

    def test_other_church_day_after_start_does_not_trigger_fasting_pushes(self, delay):
        fast = self.lent((-2, -1))
        fast.days.create(date=self.now.date(), church=TestDataFactory.create_church())
        self.join(fast)
        tasks.send_daily_fast_push_notification_task()
        tasks.send_ongoing_fast_push_notification_task()
        delay.assert_not_called()

    def test_only_day_zero_has_no_fasting_reminders(self, delay):
        self.join(self.lent((0,)))
        self.upcoming()
        tasks.send_daily_fast_push_notification_task()
        tasks.send_ongoing_fast_push_notification_task()
        delay.assert_not_called()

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

    def assert_groups(self, delay, expected, daily=False):
        self.assertEqual(delay.call_count, len(expected))
        calls = {call.args[1]['fast_id']: call.args for call in delay.call_args_list}
        for fast, users in expected.items():
            message, data, user_ids, kind = calls[fast.pk]
            self.assertCountEqual(user_ids, users)
            self.assertEqual(data['screen'], f'fast/{fast.pk}')
            self.assertEqual(data['fast_name'], fast.name)
            if daily:
                self.assertEqual((message, kind), (tasks.DAILY_FAST_MESSAGE, 'daily_fast'))
            else:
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

    def test_daily_selects_one_fast_per_church_without_membership(self, delay):
        TestDataFactory.create_day(date=self.now.date())
        tasks.Profile.objects.create(user=TestDataFactory.create_user(), church=None)
        expected = {}
        for weekly_first in (True, False):
            church = TestDataFactory.create_church()
            if weekly_first:
                self.fast('Friday Fasts', church=church)
            longer = self.fast('Lent', (0, 1), church)
            if not weekly_first:
                self.fast('Friday Fasts', church=church)
            self.fast('Advent', church=church)
            expected[longer] = [
                TestDataFactory.create_profile(
                    church=church, receive_daily_fast_push_notifications=True, include_weekly_fasts_in_notifications=weekly,
                ).user_id for weekly in (False, True)
            ]
        weekly = self.fast('Wednesday Fasts')
        expected[weekly] = [TestDataFactory.create_profile(
            church=weekly.church, receive_daily_fast_push_notifications=True, include_weekly_fasts_in_notifications=True,
        ).user_id]
        TestDataFactory.create_profile(church=weekly.church, receive_daily_fast_push_notifications=True, include_weekly_fasts_in_notifications=False)

        tasks.send_daily_fast_push_notification_task()
        self.assert_groups(delay, expected, daily=True)

    def test_ongoing_uses_first_english_devotional_by_order(self, delay):
        fast = self.fast('Lent')
        self.join(fast)
        day = fast.days.get()
        for language, order, title in [('hy', 1, 'Armenian'), ('en', 3, 'Later'), ('en', 2, 'Mercy')]:
            day.devotionals.create(language_code=language, order=order, video=TestDataFactory.create_video(title))
        tasks.send_ongoing_fast_push_notification_task()
        delay.assert_called_once()
        self.assertIn('Mercy', delay.call_args.args[0])

    def test_ongoing_omits_title_for_armenian_only_or_no_devotional(self, delay):
        fast = self.fast('Lent')
        fast.days.get().devotionals.create(language_code='hy', video=TestDataFactory.create_video('Armenian'))
        other = self.fast('Advent')
        self.join(fast)
        self.join(other)
        tasks.send_ongoing_fast_push_notification_task()
        self.assertCountEqual(
            [call.args[0] for call in delay.call_args_list],
            [tasks.ONGOING_FAST_MESSAGE.format(fast_name=f.name) for f in (fast, other)],
        )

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
        with self.assertNumQueries(5):
            self.upcoming()
        with self.assertNumQueries(6):
            tasks.send_ongoing_fast_push_notification_task()

    def test_queue_failure_surfaces_after_other_groups_run_once(self, delay):
        fasts = [self.fast(name) for name in ('Advent', 'Lent', 'Nineveh')]
        for fast in fasts:
            self.join(fast)
            fast.culmination_feast_date = self.now.date()
            fast.save()
        for run in (self.upcoming, tasks.send_ongoing_fast_push_notification_task,
                    tasks.send_daily_fast_push_notification_task,
                    tasks.send_culmination_feast_push_notification_task):
            with self.subTest(run=run):
                delay.reset_mock()
                delay.side_effect = [None, OSError('broker unavailable'), None]
                with self.assertLogs('notifications.tasks', level='ERROR'), self.assertRaises(RuntimeError):
                    run()
                self.assertCountEqual([c.args[1]['fast_id'] for c in delay.call_args_list], [f.pk for f in fasts])
                delay.reset_mock()
                delay.side_effect = None
                run()
                delay.assert_called_once()
