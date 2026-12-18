from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from hub.models import Profile


class ProfileAdminAttributionTests(TestCase):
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
