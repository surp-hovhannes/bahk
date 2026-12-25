from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from tests.fixtures.test_data import TestDataFactory


DEFAULTS = {
    "receive_encouragement_push_notifications": False,
    "receive_prayer_nudge_push_notifications": False,
    "receive_prayer_updates_push_notifications": True,
}


class ProfileNotificationPreferenceTests(APITestCase):
    def setUp(self):
        self.profile = TestDataFactory.create_profile()
        self.client.force_authenticate(self.profile.user)
        self.url = reverse("profile-detail")

    def assert_preferences(self, response, expected):
        self.assertEqual(response.status_code, 200)
        self.profile.refresh_from_db()
        for field, value in expected.items():
            self.assertIs(response.data[field], value)
            self.assertIs(getattr(self.profile, field), value)

    def test_new_profile_defaults(self):
        self.assert_preferences(self.client.get(self.url), DEFAULTS)

    def test_multipart_put_preserves_omitted_preferences(self):
        enabled = dict.fromkeys(DEFAULTS, True)
        self.assert_preferences(self.client.patch(self.url, enabled, format="json"), enabled)

        response = self.client.put(self.url, {"receive_daily_fast_push_notifications": True}, format="multipart")
        self.assert_preferences(response, enabled)
        self.assertTrue(self.profile.receive_daily_fast_push_notifications)

        field = "receive_prayer_updates_push_notifications"
        response = self.client.put(self.url, {field: False}, format="multipart")
        self.assert_preferences(response, {**enabled, field: False})

    def test_single_field_patches_and_legacy_update(self):
        expected = DEFAULTS.copy()
        for field, default in DEFAULTS.items():
            response = self.client.patch(self.url, {field: not default}, format="json")
            expected[field] = not default
            self.assert_preferences(response, expected)

        response = self.client.put(self.url, {"receive_daily_fast_push_notifications": True}, format="json")
        self.assert_preferences(response, expected)
        self.assertTrue(self.profile.receive_daily_fast_push_notifications)


class ProfileNotificationMigrationTests(TransactionTestCase):
    before = ("hub", "0074_pending_apple_revocation")
    after = ("hub", "0075_profile_notification_preferences")

    def test_existing_profiles_and_old_code_inserts(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        old_apps = executor.migrate([self.before]).apps
        User = old_apps.get_model("auth", "User")
        OldProfile = old_apps.get_model("hub", "Profile")
        preferences = {
            "receive_upcoming_fast_reminders": True,
            "receive_upcoming_fast_push_notifications": False,
            "receive_ongoing_fast_push_notifications": False,
            "receive_daily_fast_push_notifications": True,
            "receive_weekly_prayer_request_push_notifications": True,
            "include_weekly_fasts_in_notifications": True,
            "receive_promotional_emails": False,
        }
        OldProfile.objects.create(user=User.objects.create(username="existing"), **preferences)

        apps = MigrationExecutor(connection).migrate([self.after]).apps
        Profile = apps.get_model("hub", "Profile")
        # The old model omits all three new columns, as a rolling deploy would.
        OldProfile.objects.create(user=User.objects.create(username="legacy"), **preferences)
        expected = {**preferences, **DEFAULTS}
        self.assertEqual(list(Profile.objects.values(*expected)), [expected, expected])

        MigrationExecutor(connection).migrate([self.before])
        self.assertEqual(list(OldProfile.objects.values(*preferences)), [preferences, preferences])
