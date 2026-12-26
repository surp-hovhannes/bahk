from datetime import date

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from hub.models import Church, Day, Fast
from hub.serializers import FastSerializer
from hub.views.fast import FastListView


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}})
class FastInvitationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.church = Church.objects.create(name="Invitation Church")
        cls.fast = Fast.objects.create(name="Test Fast", church=cls.church)
        cls.day = date(2027, 3, 1)
        Day.objects.create(fast=cls.fast, church=cls.church, date=cls.day)

    def setUp(self):
        self.enterContext(translation.override(translation.get_language()))

    def test_invitation_and_day_zero_on_all_endpoints(self):
        for english, armenian, lang, expected, day_zero in [
            ("EN", "HY", "en", "EN", True),
            ("EN", "HY", "hy", "HY", True),
            ("EN", None, "hy", "EN", False),
            (None, "HY", "en", None, False),
            (None, "HY", "hy", "HY", False),
            (None, None, "en", None, False),
            (None, None, "hy", None, False),
        ]:
            self.fast.invitation = english
            self.fast.invitation_hy = armenian
            self.fast.has_day_zero = day_zero
            self.fast.save()
            for endpoint, args, params in [
                ("fast-list", [], {"start_date": self.day, "end_date": self.day}),
                ("fast-detail", [self.fast.pk], {}),
                ("fast-by-date", [], {"date": self.day}),
            ]:
                with self.subTest(endpoint=endpoint, lang=lang, expected=expected):
                    response = self.client.get(
                        reverse(endpoint, args=args), {**params, "church_id": self.church.pk, "lang": lang}
                    )
                    self.assertEqual(response.status_code, 200)
                    data = response.json()
                    if endpoint == "fast-list":
                        data = data[0]
                    elif endpoint == "fast-by-date":
                        data = data["results"][0]
                    self.assertEqual(data["id"], self.fast.pk)
                    self.assertEqual(data["invitation"], expected)
                    self.assertIs(data["has_day_zero"], day_zero)

    def test_day_zero_is_read_only(self):
        self.assertTrue(FastSerializer().fields["has_day_zero"].read_only)

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "fast-invitation"}}
    )
    def test_pre_migration_list_cache(self):
        self.addCleanup(cache.clear)
        day = self.day.isoformat()
        params = {"church_id": self.church.pk, "start_date": day, "end_date": day, "tz": "UTC"}
        url = reverse("fast-list")
        self.assertEqual(self.client.get(url, params).status_code, 200)
        key = FastListView().get_cache_key(self.church.pk, day, day, "UTC")
        queryset = cache.get(key)
        del queryset[0].__dict__["invitation"]
        cache.set(key, queryset)
        Fast.objects.filter(pk=self.fast.pk).update(invitation="EN", name="Uncached")
        data = self.client.get(url, {**params, "lang": "hy"}).json()[0]
        self.assertEqual(data["name"], self.fast.name)
        self.assertEqual(data["invitation"], "EN")


class FastInvitationAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="testpassword"
        )
        cls.church = Church.objects.create(name="Invitation Church")
        cls.source = Fast.objects.create(name="Source", church=cls.church, invitation="EN", invitation_hy="HY")

    def setUp(self):
        self.enterContext(translation.override(translation.get_language()))
        self.client.force_login(self.admin)

    def test_change_page_has_one_input_per_language(self):
        response = self.client.get(reverse("admin:hub_fast_change", args=[self.source.pk]))
        fields = response.context["adminform"].form.fields
        invitations = {name for name in fields if name.startswith("invitation")}
        self.assertEqual(invitations, {"invitation_en", "invitation_hy"})
        for name in invitations:
            self.assertFalse(fields[name].disabled)
            self.assertEqual(fields[name].help_text, Fast._meta.get_field("invitation").help_text)
        self.assertContains(response, 'name="invitation_en"', count=1)
        self.assertContains(response, 'name="invitation_hy"', count=1)
        self.assertNotContains(response, 'name="invitation"')

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}})
    def assert_api_invitation(self, fast, lang, expected):
        response = self.client.get(reverse("fast-detail", args=[fast.pk]), {"lang": lang})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["invitation"], expected)

    def change_invitation(self, english, armenian=""):
        url = reverse("admin:hub_fast_change", args=[self.source.pk])
        form = self.client.get(url).context["adminform"].form
        data = {field.name: field.value() or "" for field in form}
        data.update(image="", invitation_en=english, invitation_hy=armenian)
        response = self.client.post(url, data)
        self.assertRedirects(response, reverse("admin:hub_fast_changelist"), fetch_redirect_response=False)

    def test_change_blank_invitations_return_null(self):
        self.change_invitation("")
        for lang in ("en", "hy"):
            with self.subTest(lang=lang):
                self.assert_api_invitation(self.source, lang, None)

    def test_change_blank_armenian_falls_back_to_english(self):
        self.change_invitation("Edited")
        self.assert_api_invitation(self.source, "hy", "Edited")

    def test_change_armenian_only_invitation(self):
        self.change_invitation("", "Հրավեր")
        self.source.refresh_from_db()
        self.assertFalse(self.source.invitation)
        self.assertEqual(self.source.invitation_hy, "Հրավեր")
        self.assert_api_invitation(self.source, "en", None)
        self.assert_api_invitation(self.source, "hy", "Հրավեր")

    def submit(self, url, invitation):
        response = self.client.post(
            url,
            {
                "name": "Source",
                "church": self.church.pk,
                "invitation": invitation,
                "first_day": "2028-03-01",
                "last_day": "2028-03-02",
            },
        )
        self.assertRedirects(response, reverse("admin:hub_fast_changelist"), fetch_redirect_response=False)
        return Fast.objects.exclude(pk=self.source.pk).get()

    def test_create_with_dates(self):
        fast = self.submit(reverse("admin:create-fast-with-dates"), "New")
        self.assertEqual(fast.invitation, "New")

    def duplicate(self, invitation):
        url = reverse("admin:duplicate-fast-with-new-dates", args=[self.source.pk])
        initial = self.client.get(url).context["form"]["invitation"].value()
        self.assertEqual(initial, "EN")
        fast = self.submit(url, initial if invitation is None else invitation)
        self.assertEqual(fast.invitation_hy, "HY")
        return fast

    def test_duplicate_prefills_english(self):
        self.assertEqual(self.duplicate(None).invitation, "EN")

    def test_duplicate_preserves_english_edit(self):
        fast = self.duplicate("Edited")
        self.assertEqual(fast.invitation, "Edited")
        self.assert_api_invitation(fast, "hy", "HY")

    def test_duplicate_preserves_cleared_english(self):
        fast = self.duplicate("")
        self.assertFalse(fast.invitation)
        self.assert_api_invitation(fast, "hy", "HY")

    def test_cleared_duplicate_without_armenian_returns_null(self):
        self.source.invitation_hy = None
        self.source.save()
        fast = self.submit(reverse("admin:duplicate-fast-with-new-dates", args=[self.source.pk]), "")
        for lang in ("en", "hy"):
            with self.subTest(lang=lang):
                self.assert_api_invitation(fast, lang, None)
