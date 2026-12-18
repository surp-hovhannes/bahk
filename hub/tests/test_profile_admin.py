from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from hub.models import Profile


class ProfileAdminAttributionTests(TestCase):
    def test_changelist_filters_do_not_attribute_the_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="password"
        )
        profile = Profile.objects.create(user=admin)
        member = get_user_model().objects.create_user(username="member", email="member@example.com")
        filters = {"utm_source": "newsletter", "join_source": "email_link"}
        matching_profile = Profile.objects.create(user=member, **filters)

        self.client.force_login(admin)
        response = self.client.get(reverse("admin:hub_profile_changelist"), filters)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [matching_profile])
        profile.refresh_from_db()
        self.assertIsNone(profile.utm_source)
        self.assertIsNone(profile.join_source)

    def test_change_form_shows_read_only_attribution(self):
        admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="password"
        )
        values = {"utm_source": "newsletter", "utm_campaign": "lent2026", "join_source": "email_link"}
        profile = Profile.objects.create(user=admin, **values)
        self.client.force_login(admin)
        response = self.client.get(reverse("admin:hub_profile_change", args=[profile.pk]))
        for field, value in values.items():
            self.assertContains(response, value)
            self.assertNotContains(response, f'name="{field}"')
        filters = response.context["adminform"].model_admin.list_filter
        self.assertIn("utm_source", filters)
        self.assertIn("join_source", filters)
