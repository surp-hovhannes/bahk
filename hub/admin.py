"""Admin forms."""

import datetime
import re

from django.contrib import admin
from django.db import models
from django.db.models.functions import Coalesce
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, JsonResponse
from markdownx.admin import MarkdownxModelAdmin

from django.db import transaction

from bahk.admin_media import admin_thumbnail
from hub.forms import (
    AddDaysToFastAdminForm,
    CombinedDevotionalForm,
    CreateFastWithDatesAdminForm,
    SUPPORTED_LANGUAGES,
)
from learning_resources.models import Video
from hub.models import (
    BibleVerse,
    Church,
    Day,
    Devotional,
    DevotionalSet,
    Fast,
    Feast,
    FeastContext,
    LLMPrompt,
    PassageText,
    PatristicQuote,
    Profile,
    Reading,
    ReadingContext,
    FastIntention,
    SocialIdentity,
)
from hub.services.bible_api_service import BibleAPIService
from hub.services.feast_contexts import (
    FeastContextRegenerationUnavailable,
    enqueue_feast_context_regeneration,
)
from hub.services.reading_text_service import bible_api_budgets, fetch_all_reading_texts
from hub.services.llm_models import can_activate
from hub.tasks import (
    generate_reading_context_task,
    match_icon_to_feast_task,
    fetch_armenian_reading_text_task,
)

_MAX_NUM_TO_SHOW = 3  # maximum object names to show in list


def _concatenate_queryset(queryset, delim=", ", num=_MAX_NUM_TO_SHOW):
    needs_ellipsis = len(queryset) > num
    return delim.join([str(obj) for obj in queryset][:num]) + (needs_ellipsis * ",...")


def _get_fk_links_url(fk_queryset, fk_name, max_num_to_show=_MAX_NUM_TO_SHOW):
    num_to_display = min(fk_queryset.count(), max_num_to_show)

    args = []
    is_partial_list = False
    for i, fk in enumerate(fk_queryset):
        if i == num_to_display:
            is_partial_list = True  # not all fasts will be shown
            break
        url = reverse(f"admin:hub_{fk_name}_change", args=[fk.pk])
        args += [url, fk]

    format_string = ", ".join(num_to_display * ['<a href="{}">{}</a>'])
    # add ellipsis if only partial list of fasts shown
    format_string += ",..." if is_partial_list else ""

    return format_html(format_string, *args)


@admin.register(Church, site=admin.site)
class ChurchAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "fast_links",
    )
    ordering = ("name",)
    search_fields = ("name", "name_en", "name_hy")
    list_display_links = (
        "name",
        "fast_links",
    )

    def fast_links(self, church):
        return _get_fk_links_url(church.fasts.all(), "fast")

    fast_links.short_description = "Fasts"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("fasts")


@admin.register(Devotional, site=admin.site)
class DevotionalAdmin(admin.ModelAdmin):
    list_display = ("video_preview", "title", "fast", "date", "language_code", "order")
    list_filter = ("day__fast", "day__date", "language_code")
    ordering = ("-day__date", "order", "language_code")
    search_fields = ("video__title", "description")
    autocomplete_fields = ("video", "day")
    exclude = ("description",)
    readonly_fields = ("video_preview", "effective_description")
    date_hierarchy = "day__date"

    fieldsets = (
        (None, {
            'fields': ('day', 'video', 'video_preview', 'language_code', 'order'),
        }),
        ('Description', {
            'description': (
                'Leave blank to use the video description (shown below as '
                '<strong>Effective description</strong>). '
                'Fill in to override the video description for this devotional.'
            ),
            'fields': ('description_en', 'description_hy', 'effective_description'),
        }),
    )

    def effective_description(self, obj):
        """Show the description the API will actually return."""
        if not obj or not obj.pk:
            return "-"
        desc = obj.description
        if desc:
            return f"{desc} (from devotional)"
        if obj.video and obj.video.description:
            return f"{obj.video.description} (from video)"
        return "(none)"

    effective_description.short_description = "Effective description (read-only)"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "video", "day", "day__fast", "day__church"
        )

    @admin.display(description="Video")
    def video_preview(self, obj):
        video = obj.video if obj else None
        return admin_thumbnail(
            video,
            sources=("cached_thumbnail_url", "thumbnail_small", "thumbnail"),
            link_source="thumbnail",
            alt=f"Thumbnail for {video.title}" if video else "Video thumbnail",
            size="portrait",
            fallback="No thumbnail",
        )

    def title(self, obj):
        return obj.video.title if obj.video else ""

    title.admin_order_field = "video__title"

    def fast(self, obj):
        return obj.day.fast if obj.day else ""

    fast.admin_order_field = "day__fast__name"

    def date(self, obj):
        return obj.day.date if obj.day else ""

    date.admin_order_field = "day__date"

    def get_urls(self):
        return [
            path(
                "create_combined/",
                self.admin_site.admin_view(self.create_combined_devotional),
                name="create-combined-devotional",
            ),
            path(
                "lookup_fast_by_date/",
                self.admin_site.admin_view(self.lookup_fast_by_date),
                name="lookup-fast-by-date",
            ),
        ] + super().get_urls()

    def lookup_fast_by_date(self, request):
        """AJAX endpoint: given a date, return the fast(s) associated with existing Days."""
        date_str = request.GET.get("date", "")
        if not date_str:
            return JsonResponse({"fasts": []})
        days = Day.objects.filter(date=date_str, fast__isnull=False).select_related("fast")
        fasts = [{"id": day.fast.id, "name": str(day.fast)} for day in days]
        # Deduplicate (multiple Days on the same date with different churches but same fast)
        seen = set()
        unique_fasts = []
        for f in fasts:
            if f["id"] not in seen:
                seen.add(f["id"])
                unique_fasts.append(f)
        return JsonResponse({"fasts": unique_fasts})

    def _get_or_create_video(self, data, lang):
        """Return an existing or newly created Video for the given language."""
        video = data.get(f'existing_video_{lang}')
        if video:
            if video.category != 'devotional':
                video.category = 'devotional'
                video.save(update_fields=['category'])
            return video

        video = Video(
            title=data[f'video_title_{lang}'],
            description=data[f'video_description_{lang}'],
            video=data[f'video_file_{lang}'],
            category='devotional',
            language_code=lang,
        )
        if data.get(f'video_thumbnail_{lang}'):
            video.thumbnail = data[f'video_thumbnail_{lang}']
        video.save()
        return video

    def create_combined_devotional(self, request):
        """View to create videos and devotionals for selected languages."""
        if request.method == "POST":
            form = CombinedDevotionalForm(request.POST, request.FILES)
            if form.is_valid():
                data = form.cleaned_data
                try:
                    with transaction.atomic():
                        # 1. Get or create Day
                        day, _ = Day.objects.get_or_create(
                            date=data['date'],
                            fast=data['fast'],
                            defaults={'church': data['fast'].church},
                        )

                        # 2. Create video + devotional for each selected language
                        selected_languages = data['languages']
                        first_devotional = None
                        for lang in selected_languages:
                            video = self._get_or_create_video(data, lang)
                            devotional = Devotional.objects.create(
                                day=day,
                                video=video,
                                description=data.get(f'devotional_description_{lang}') or '',
                                order=data.get('order'),
                                language_code=lang,
                            )
                            if first_devotional is None:
                                first_devotional = devotional

                    lang_names = ', '.join(
                        name for code, name, _ in SUPPORTED_LANGUAGES
                        if code in selected_languages
                    )
                    messages.success(
                        request,
                        f"Devotionals created successfully for: {lang_names}.",
                    )
                    return redirect(
                        reverse(
                            f"admin:{self.opts.app_label}_{self.opts.model_name}_change",
                            args=[first_devotional.pk],
                        )
                    )
                except Exception as e:
                    messages.error(request, f"Error creating devotionals: {e}")
        else:
            form = CombinedDevotionalForm()

        context = dict(
            self.admin_site.each_context(request),
            opts=Devotional._meta,
            title="Add devotional",
            form=form,
            language_fields=form.get_language_fields(),
        )
        return TemplateResponse(
            request,
            "admin/hub/devotional/create_combined.html",
            context,
        )


@admin.register(DevotionalSet, site=admin.site)
class DevotionalSetAdmin(admin.ModelAdmin):
    list_display = ('title', 'fast', 'number_of_days', 'image_preview', 'created_at')
    search_fields = ('title', 'description', 'fast__name')
    list_filter = ('fast', 'created_at', 'updated_at')
    readonly_fields = ('created_at', 'updated_at', 'image_preview', 'number_of_days')
    autocomplete_fields = ('fast',)
    actions = ['duplicate_devotional_sets']
    fieldsets = (
        (None, {
            'fields': ('title', 'description', 'fast')
        }),
        ('Media', {
            'fields': ('image', 'image_preview')
        }),
        ('Statistics', {
            'fields': ('number_of_days',),
            'classes': ('collapse',)
        }),
        ('Metadata', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        })
    )

    def image_preview(self, obj):
        return admin_thumbnail(
            obj,
            sources=("cached_thumbnail_url", "thumbnail", "image"),
            link_source="image",
            alt=f"Image for {obj.title}" if obj else "Devotional set image",
            fallback="No image",
        )

    image_preview.short_description = 'Image Preview'

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("fast").annotate(
            _admin_devotional_count=models.Count(
                "fast__days__devotionals", distinct=True
            )
        )

    @admin.display(description='Number of Days', ordering='_admin_devotional_count')
    def number_of_days(self, obj):
        if hasattr(obj, '_admin_devotional_count'):
            return obj._admin_devotional_count
        return obj.number_of_days

    def duplicate_devotional_sets(self, request, queryset):
        success_count = 0
        for devotional_set in queryset:
            try:
                self._duplicate_devotional_set(devotional_set)
                success_count += 1
            except ValueError as e:
                self.message_user(
                    request,
                    f'Error duplicating "{devotional_set.title}": {e}',
                    level=messages.ERROR,
                )
                return
        self.message_user(
            request,
            f"Successfully duplicated {success_count} devotional set(s).",
            level=messages.SUCCESS,
        )

    duplicate_devotional_sets.short_description = (
        "Duplicate selected devotional sets to current year's fast"
    )

    def _find_target_fast(self, old_fast):
        """Auto-detect the target fast for duplication.

        Looks for a fast in the current year for the same church that has the
        same base name (year stripped), same day count, and no DevotionalSet.
        Raises ValueError if zero or multiple candidates are found.
        """
        current_year = datetime.date.today().year
        old_day_count = Day.objects.filter(fast=old_fast).count()
        year_re = re.compile(r'\s*\b(19|20)\d{2}\b\s*')
        old_name_base = year_re.sub(' ', old_fast.name_en or old_fast.name).strip()

        fasts_with_sets = DevotionalSet.objects.values_list('fast_id', flat=True)
        candidates = (
            Fast.objects.filter(church=old_fast.church, year=current_year)
            .exclude(pk__in=fasts_with_sets)
            .annotate(day_count=models.Count('days'))
            .filter(day_count=old_day_count)
        )

        # Narrow by name: strip years and compare base names
        name_matches = [
            f for f in candidates
            if year_re.sub(' ', f.name_en or f.name).strip() == old_name_base
        ]

        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) == 0:
            raise ValueError(
                f"No eligible {current_year} fast found for {old_fast.church} "
                f"matching name \"{old_name_base}\" with {old_day_count} days "
                f"and no existing DevotionalSet."
            )
        raise ValueError(
            f"Multiple eligible {current_year} fasts found for {old_fast.church} "
            f"matching name \"{old_name_base}\"; cannot auto-detect target."
        )

    def _duplicate_devotional_set(self, devotional_set):
        """Duplicate a DevotionalSet and its Devotionals to the auto-detected target fast."""
        old_fast = devotional_set.fast
        target_fast = self._find_target_fast(old_fast)

        current_year = str(datetime.date.today().year)
        year_re = re.compile(r'\b(19|20)\d{2}\b')

        def _update_year(text):
            return year_re.sub(current_year, text) if text else text

        with transaction.atomic():
            DevotionalSet.objects.create(
                title_en=_update_year(devotional_set.title_en),
                title_hy=_update_year(devotional_set.title_hy),
                description_en=devotional_set.description_en,
                description_hy=devotional_set.description_hy,
                image=devotional_set.image,
                fast=target_fast,
            )

            old_days = list(Day.objects.filter(fast=old_fast).order_by('date'))
            new_days = list(Day.objects.filter(fast=target_fast).order_by('date'))
            day_mapping = {old.pk: new for old, new in zip(old_days, new_days)}

            old_devotionals = (
                Devotional.objects.filter(day__fast=old_fast)
                .select_related('day', 'video')
                .order_by('day__date', 'order', 'language_code')
            )
            for old_dev in old_devotionals:
                new_day = day_mapping.get(old_dev.day_id)
                if new_day:
                    Devotional.objects.create(
                        day=new_day,
                        video=old_dev.video,
                        order=old_dev.order,
                        language_code=old_dev.language_code,
                        description_en=old_dev.description_en,
                        description_hy=old_dev.description_hy,
                    )


@admin.register(Fast, site=admin.site)
class FastAdmin(admin.ModelAdmin):
    list_display = (
        "get_name",
        "church_link",
        "get_days",
        "culmination_feast_date",
        "get_description",
        "image_preview",
        "participant_count",
    )
    list_display_links = ["get_name"]
    ordering = ("-year", "church", "name")
    list_filter = ("church", "year")
    search_fields = ("name", "name_en", "name_hy", "description", "church__name", "=year")
    search_help_text = "Search by fast name, description, church, or exact year."
    sortable_by = ("get_name", "church_link", "culmination_feast_date", "participant_count")
    autocomplete_fields = ("church",)
    readonly_fields = ("image_preview",)
    exclude = ("name", "description", "invitation", "invitation_i18n", "culmination_feast")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in {"invitation_en", "invitation_hy"}:
            kwargs["help_text"] = Fast._meta.get_field("invitation").help_text
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        queryset = queryset.select_related("church").prefetch_related(
            models.Prefetch("days", queryset=Day.objects.order_by("date"))
        ).annotate(_admin_participant_count=models.Count("profiles", distinct=True))
        return queryset

    def get_name(self, fast):
        return fast

    get_name.short_description = "Fast Name"
    get_name.admin_order_field = "name"

    @admin.display(description="Church", ordering="church__name")
    def church_link(self, fast):
        if not fast.church:
            return ""
        url = reverse("admin:hub_church_change", args=[fast.church.pk])
        return format_html('<a href="{}">{}</a>', url, fast.church.name)

    def get_days(self, fast):
        return _concatenate_queryset(fast.days.all(), ", ", 5)

    get_days.short_description = "Days"

    def get_description(self, fast):
        if not fast.description:
            return ""
        t = Truncator(fast.description)
        return t.chars(25)

    get_description.short_description = "Description"

    @admin.display(description="Image")
    def image_preview(self, fast):
        return admin_thumbnail(
            fast,
            sources=("cached_thumbnail_url", "image_thumbnail", "image"),
            link_source="image",
            alt=f"Image for {fast}" if fast else "Fast image",
            fallback="No image",
        )

    def participant_count(self, fast):
        return fast._admin_participant_count

    participant_count.short_description = "Participants"
    participant_count.admin_order_field = "_admin_participant_count"

    def get_urls(self):
        """Add endpoints to admin views."""
        return [
            path(
                "create_fast_with_dates/",
                self.admin_site.admin_view(self.create_fast_with_dates),
                name="create-fast-with-dates",
            ),
            path(
                "<int:pk>/change/duplicate_fast_with_new_dates/",
                self.admin_site.admin_view(self.duplicate_fast_with_new_dates),
                name="duplicate-fast-with-new-dates",
            ),
            path(
                "<int:pk>/change/add_days_to_fast/",
                self.admin_site.admin_view(self.add_days_to_fast),
                name="add-days-to-fast",
            ),
        ] + super().get_urls()

    def add_days_to_fast(self, request, pk):
        """View to add days to a fast."""
        fast = Fast.objects.get(pk=pk)
        # form submitted with data
        if request.method == "POST":
            form = AddDaysToFastAdminForm(request.POST)
            if form.is_valid():
                days = [
                    Day.objects.get_or_create(date=date)[0]
                    for date in form.cleaned_data["dates"]
                ]
                fast.days.add(*days)

                obj_url = reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"
                )

                return redirect(to=obj_url)
        else:
            form = AddDaysToFastAdminForm()

        fast_name = Fast.objects.get(pk=pk).name
        context = dict(
            self.admin_site.each_context(request),
            opts=Fast._meta,
            title=f"Add days to {fast_name}",
            form=form,
            fast_name=fast_name,
        )

        return TemplateResponse(request, "add_days_to_fast.html", context)

    def create_fast_with_dates(self, request):
        """View to create fast along with its dates."""
        # form submitted with data
        if request.method == "POST":
            form = CreateFastWithDatesAdminForm(request.POST)
            if form.is_valid():
                fast = form.save()
                data = form.cleaned_data

                # create days for fast
                dates = [
                    data["first_day"] + datetime.timedelta(days=num_days)
                    for num_days in range(data["length_of_fast"])
                ]
                for date in dates:
                    Day.objects.create(date=date, fast=fast, church=data["church"])

                # Derive year from the first created day
                if dates:
                    fast.year = dates[0].year
                fast.save(update_fields=["year"])

                # go back to fast admin page
                obj_url = reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"
                )

                return redirect(to=obj_url)
        else:
            form = CreateFastWithDatesAdminForm()

        context = dict(
            self.admin_site.each_context(request),
            opts=Fast._meta,
            title="Create fast with dates",
            form=form,
        )

        return TemplateResponse(request, "create_fast_with_dates.html", context)

    def duplicate_fast_with_new_dates(self, request, pk):
        """View to duplicate fast with new dates for a new year. Previous participants are not added."""
        old_fast = Fast.objects.get(pk=pk)
        # form submitted with data
        if request.method == "POST":
            form = CreateFastWithDatesAdminForm(request.POST)
            if form.is_valid():
                duplicate_fast = form.save()
                data = form.cleaned_data

                # use previous fast's image since not set in form
                duplicate_fast.image = old_fast.image
                duplicate_fast.image_thumbnail = old_fast.image_thumbnail

                # Copy translated fields (django-modeltrans stores in _en, _hy suffixes)
                # This ensures all language versions are preserved
                duplicate_fast.name_en = old_fast.name_en
                duplicate_fast.name_hy = old_fast.name_hy
                duplicate_fast.description_en = old_fast.description_en
                duplicate_fast.description_hy = old_fast.description_hy
                # The form already saved the submitted English invitation, including a blank.
                duplicate_fast.invitation_hy = old_fast.invitation_hy
                duplicate_fast.culmination_feast_en = old_fast.culmination_feast_en
                duplicate_fast.culmination_feast_hy = old_fast.culmination_feast_hy
                duplicate_fast.culmination_feast_salutation_en = old_fast.culmination_feast_salutation_en
                duplicate_fast.culmination_feast_salutation_hy = old_fast.culmination_feast_salutation_hy
                duplicate_fast.culmination_feast_message_en = old_fast.culmination_feast_message_en
                duplicate_fast.culmination_feast_message_hy = old_fast.culmination_feast_message_hy
                duplicate_fast.culmination_feast_message_attribution_en = old_fast.culmination_feast_message_attribution_en
                duplicate_fast.culmination_feast_message_attribution_hy = old_fast.culmination_feast_message_attribution_hy

                # days
                dates = [
                    data["first_day"] + datetime.timedelta(days=num_days)
                    for num_days in range(data["length_of_fast"])
                ]
                days = [Day.objects.get_or_create(date=date)[0] for date in dates]
                duplicate_fast.days.set(days)
                duplicate_fast.save()  # run save method to ensure year is set

                # go back to fast admin page
                obj_url = reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"
                )

                return redirect(to=obj_url)
        else:
            form = CreateFastWithDatesAdminForm(
                initial={
                    "name": old_fast.name,
                    "church": old_fast.church,
                    "culmination_feast": old_fast.culmination_feast,
                    "culmination_feast_salutation": old_fast.culmination_feast_salutation,
                    "culmination_feast_message": old_fast.culmination_feast_message,
                    "culmination_feast_message_attribution": old_fast.culmination_feast_message_attribution,
                    "description": old_fast.description,
                    "invitation": old_fast.invitation,
                    "url": old_fast.url,
                }
            )

        fast_name = Fast.objects.get(pk=pk).name
        context = dict(
            self.admin_site.each_context(request),
            opts=Fast._meta,
            title=f"Duplicate {fast_name} with new dates",
            form=form,
            fast_name=fast_name,
        )

        return TemplateResponse(request, "duplicate_fast_with_new_dates.html", context)


@admin.register(Profile, site=admin.site)
class ProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "church_link",
        "fast_links",
        "name",
        "location",
        "profile_image_preview",
        "joined_date",
    )
    list_display_links = ("user", "church_link", "fast_links", "profile_image_preview")
    ordering = ("church", "user")
    list_filter = ("church", "fasts", "user__date_joined", "utm_source", "join_source")
    search_fields = (
        "user__email", "user__username", "user__first_name", "user__last_name",
        "name", "location",
    )
    search_help_text = "Search by account email/name, profile name, or location."
    sortable_by = ("user", "church_link", "name", "location", "joined_date")
    autocomplete_fields = ("user", "church", "fasts")
    readonly_fields = ("profile_image_preview", "utm_source", "utm_campaign", "join_source")

    @admin.display(description="Church", ordering="church__name")
    def church_link(self, profile):
        if not profile.church:
            return ""
        url = reverse("admin:hub_church_change", args=[profile.church.pk])
        return format_html('<a href="{}">{}</a>', url, profile.church.name)

    def fast_links(self, profile):
        return _get_fk_links_url(profile.fasts.all(), "fast")

    fast_links.short_description = "Fasts"

    def joined_date(self, profile):
        return profile.user.date_joined

    joined_date.short_description = "Joined"
    joined_date.admin_order_field = "user__date_joined"

    @admin.display(description="Profile Image")
    def profile_image_preview(self, profile):
        return admin_thumbnail(
            profile,
            sources=("cached_thumbnail_url", "profile_image_thumbnail", "profile_image"),
            link_source="profile_image",
            alt=f"Profile photo for {profile.user.email}" if profile else "Profile photo",
            size="small",
            fallback="No image",
        )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "user", "church"
        ).prefetch_related("fasts")


@admin.register(Day, site=admin.site)
class DayAdmin(admin.ModelAdmin):
    list_display = ("date", "church_link", "fast_link", "reading_links")
    ordering = (
        "church",
        "date",
    )
    list_filter = ("church", "fast")
    search_fields = ("=date", "church__name", "fast__name")
    search_help_text = "Search by ISO date (YYYY-MM-DD), church, or fast."
    autocomplete_fields = ("church", "fast")
    date_hierarchy = "date"

    @admin.display(description="Church", ordering="church__name")
    def church_link(self, day):
        if not day.church:
            return ""
        url = reverse("admin:hub_church_change", args=[day.church.pk])
        return format_html('<a href="{}">{}</a>', url, day.church.name)

    @admin.display(description="Fast", ordering="fast__name")
    def fast_link(self, day):
        if not day.fast:
            return ""
        url = reverse("admin:hub_fast_change", args=[day.fast.pk])
        return format_html('<a href="{}">{}</a>', url, day.fast.name)

    def reading_links(self, day):
        return _get_fk_links_url(day.readings.all(), "reading")

    reading_links.short_description = "Readings"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "church", "fast", "fast__church"
        ).prefetch_related("readings")


class ReadingYearFilter(admin.SimpleListFilter):
    title = "year"
    parameter_name = "year"

    def lookups(self, request, model_admin):
        years = (
            model_admin.model.objects.order_by("day__date__year")
            .values_list("day__date__year", flat=True)
            .distinct()
        )
        return [(year, year) for year in years if year is not None]

    def queryset(self, request, queryset):
        if self.value() is not None:
            year = int(self.value())
            return queryset.filter(
                day__date__gte=datetime.date(year, 1, 1),
                day__date__lte=datetime.date(year, 12, 31),
            )


@admin.register(Reading, site=admin.site)
class ReadingAdmin(admin.ModelAdmin):
    list_display = (
        "church_link",
        "day",
        "__str__",
        "book",
        "start_chapter",
        "start_verse",
        "passage_key",
    )
    list_display_links = (
        "church_link",
        "day",
        "__str__",
    )
    list_filter = (
        "day__church",
        "day__fast",
        ReadingYearFilter,
        "book",
        "start_chapter",
        "start_verse",
    )
    ordering = (
        "day",
        "book",
        "start_chapter",
        "start_verse",
    )
    search_fields = (
        "passage_key",
        "book",
        "book_en",
        "book_hy",
        "=day__date",
        "day__church__name",
        "day__fast__name",
    )
    search_help_text = "Search by passage, book, ISO date (YYYY-MM-DD), church, or fast."
    autocomplete_fields = ("day",)
    date_hierarchy = "day__date"
    actions = ["force_regenerate_context", "compare_prompts", "fetch_bible_text", "fetch_armenian_text"]
    readonly_fields = (
        "passage_key", "passage_text_summary", "fetch_text_link", "armenian_text_links",
    )
    # `book` duplicates book_en; the text columns are legacy -- text now lives in
    # PassageText, keyed by passage, and is surfaced through passage_text_summary.
    exclude = (
        "book", "text", "text_copyright", "text_version", "text_fetched_at", "fums_token",
        "text_hy_version", "text_hy_copyright", "text_hy_fetched_at", "text_hy_fums_token",
    )

    fieldsets = (
        (None, {
            'fields': ('day', 'start_chapter', 'start_verse', 'end_chapter', 'end_verse')
        }),
        ('Translations', {
            'fields': ('book_en', 'book_hy')
        }),
        ('Scripture text', {
            'fields': ('passage_key', 'passage_text_summary', 'fetch_text_link', 'armenian_text_links'),
            'description': (
                'Text is stored per passage, not per reading, so every date citing this '
                'passage shares the rows below and one retrieval serves all of them. '
                'FUMS (Fair Use Management System) tokens are required by API.Bible\'s '
                'terms of use: each is sent to the FUMS endpoint when a user views '
                'scripture, letting API.Bible track anonymized usage for rights holders.'
            ),
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "day", "day__church", "day__fast"
        )

    @admin.display(description="Stored text for this passage")
    def passage_text_summary(self, obj):
        """Show the PassageText rows this reading is served from."""
        if not obj or not obj.passage_key:
            return "-- no USFM mapping for this book, so no text can be retrieved --"
        rows = PassageText.objects.filter(passage_key=obj.passage_key).order_by("language")
        if not rows:
            return "-- not yet retrieved --"
        shared = Reading.objects.filter(passage_key=obj.passage_key).count()
        lines = [
            format_html(
                "<li><b>{}</b> ({}) — {} chars, fetched {}, FUMS token: {}{}</li>",
                row.language, row.version or "no version",
                len(row.text or ""),
                row.fetched_at.strftime("%Y-%m-%d %H:%M") if row.fetched_at else "never",
                "yes" if row.fums_token else "no",
                " — EXPIRED, withheld from responses" if row.is_expired() else "",
            )
            for row in rows
        ]
        return format_html(
            "<ul>{}</ul><p>Shared by {} reading(s).</p>",
            format_html_join("", "{}", ((line,) for line in lines)),
            shared,
        )

    def get_urls(self):
        """Add per-reading endpoints to fetch Bible text and Armenian text."""
        custom_urls = [
            path(
                "<int:pk>/fetch_bible_text/",
                self.admin_site.admin_view(self.fetch_bible_text_view),
                name="hub_reading_fetch_bible_text",
            ),
            path(
                "<int:pk>/fetch_armenian_text/",
                self.admin_site.admin_view(self.fetch_armenian_text_view),
                name="hub_reading_fetch_armenian_text",
            ),
        ]
        return custom_urls + super().get_urls()

    def fetch_text_link(self, obj):
        """Render a button to fetch/re-fetch Bible text for this reading."""
        if not obj or not obj.pk:
            return "-"
        url = reverse("admin:hub_reading_fetch_bible_text", args=[obj.pk])
        already = PassageText.objects.filter(
            passage_key=obj.passage_key, language="en",
        ).exclude(text="").exists()
        label = "Re-fetch Bible text" if already else "Fetch Bible text"
        return format_html('<a class="button" href="{}">{}</a>', url, label)

    fetch_text_link.short_description = "Fetch from API.Bible"

    def fetch_bible_text_view(self, request, pk: int):
        """Admin view to fetch Bible text for a single reading."""
        try:
            reading = Reading.objects.get(pk=pk)
        except Reading.DoesNotExist as exc:
            raise Http404 from exc
        if not self.has_change_permission(request, obj=reading):
            raise PermissionDenied

        try:
            service = BibleAPIService()
        except ValueError:
            self.message_user(
                request,
                "BIBLE_API_KEY is not configured. Cannot fetch text.",
                level=messages.ERROR,
            )
            return redirect(reverse("admin:hub_reading_change", args=[pk]))

        success = fetch_all_reading_texts(
            reading,
            langs=["en"],
            service=service,
            budgets=bible_api_budgets(include_daily=False),
        ).get("en", False)
        if success:
            self.message_user(
                request,
                f"Successfully fetched Bible text for {reading}.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"Failed to fetch Bible text for {reading}. Check logs for details.",
                level=messages.ERROR,
            )
        return redirect(reverse("admin:hub_reading_change", args=[pk]))

    def fetch_bible_text(self, request, queryset):
        """Fetch Bible text from API.Bible for the passages the selected readings cite.

        Deduplicated by ``passage_key``, so selecting a whole month of readings costs one
        call per distinct passage rather than one per row -- the same rule the refresh
        task and the public view follow.  Readings whose book has no USFM mapping have no
        key and cannot be addressed by any fetcher, so they are reported, not attempted.
        """
        try:
            service = BibleAPIService()
        except ValueError:
            self.message_user(
                request,
                "BIBLE_API_KEY is not configured. Cannot fetch text.",
                level=messages.ERROR,
            )
            return

        by_passage = {}
        unmappable = 0
        for reading in queryset:
            if not reading.passage_key:
                unmappable += 1
                continue
            by_passage.setdefault(reading.passage_key, reading)

        budgets = bible_api_budgets(include_daily=False)
        success_count = 0
        fail_count = 0
        for reading in by_passage.values():
            fetched = fetch_all_reading_texts(
                reading, langs=["en"], service=service, budgets=budgets,
            )
            if fetched.get("en", False):
                success_count += 1
            else:
                fail_count += 1

        parts = [f"Fetched text for {success_count} passage(s)."]
        if fail_count:
            parts.append(f"{fail_count} failed (check logs).")
        if unmappable:
            parts.append(f"{unmappable} reading(s) skipped: book has no USFM mapping.")
        self.message_user(
            request,
            " ".join(parts),
            level=messages.SUCCESS if (fail_count or unmappable) == 0 else messages.WARNING,
        )

    fetch_bible_text.short_description = "Fetch Bible text from API.Bible"

    def compare_prompts(self, request, queryset):
        """Redirect to a page to compare different LLM prompts for selected readings."""
        if queryset.count() != 1:
            self.message_user(
                request,
                "Please select exactly one reading to compare prompts.",
                level=messages.ERROR
            )
            return

        reading = queryset.first()
        return redirect(reverse('hub_reading_compare_prompts', args=[reading.id]))

    compare_prompts.short_description = "Compare LLM prompts for selected reading"

    def force_regenerate_context(self, request, queryset):
        """Force enqueues context regeneration for selected readings."""
        count = queryset.count()
        for reading in queryset:
            generate_reading_context_task.delay(reading.id, force_regeneration=True)
        self.message_user(
            request, f"Initiated forced regeneration for {count} readings."
        )

    force_regenerate_context.short_description = (
        "Force regenerate AI context for selected readings"
    )

    def armenian_text_links(self, reading):
        """Render a button to fetch Armenian text for this reading."""
        if not reading or not reading.pk:
            return "-"
        url = reverse("admin:hub_reading_fetch_armenian_text", args=[reading.pk])
        return format_html(
            '<a class="button" href="{}">Fetch Armenian text</a>',
            url,
        )

    armenian_text_links.short_description = "Armenian text fetch"

    def fetch_armenian_text_view(self, request, pk: int):
        """Fetch Armenian text for a single reading synchronously."""
        try:
            reading = Reading.objects.select_related("day", "day__church").get(pk=pk)
        except Reading.DoesNotExist as exc:
            raise Http404 from exc
        if not self.has_change_permission(request, obj=reading):
            raise PermissionDenied

        try:
            fetch_armenian_reading_text_task(reading.id)
            composed = PassageText.objects.filter(
                passage_key=reading.passage_key, language="hy",
            ).exclude(text="").exists()
            if composed:
                self.message_user(
                    request,
                    f"Composed Armenian text for reading {reading.id} ({reading}).",
                    level=messages.SUCCESS,
                )
            else:
                self.message_user(
                    request,
                    f"No Armenian text in the corpus for reading {reading.id} ({reading}).",
                    level=messages.WARNING,
                )
        except Exception as e:
            self.message_user(
                request,
                f"Error fetching Armenian text for reading {reading.id}: {e}",
                level=messages.ERROR,
            )
        return redirect(reverse("admin:hub_reading_change", args=[reading.pk]))

    def fetch_armenian_text(self, request, queryset):
        """Enqueue Armenian text composition for the passages the selected readings cite.

        Deduplicated by ``passage_key`` like the English action: composition is local so
        no quota is at stake, but one task per row would recompose the same passage once
        per date that cites it.
        """
        by_passage = {}
        for reading in queryset:
            if reading.passage_key:
                by_passage.setdefault(reading.passage_key, reading.id)
        for reading_id in by_passage.values():
            fetch_armenian_reading_text_task.delay(reading_id)
        self.message_user(
            request,
            f"Enqueued Armenian text fetch for {len(by_passage)} passage(s).",
            level=messages.SUCCESS,
        )

    fetch_armenian_text.short_description = "Fetch Armenian text for selected readings"

    @admin.display(description="Church", ordering="day__church__name")
    def church_link(self, reading):
        if not reading.day or not reading.day.church:
            return ""
        url = reverse("admin:hub_church_change", args=[reading.day.church.pk])
        return format_html('<a href="{}">{}</a>', url, reading.day.church.name)

@admin.register(LLMPrompt, site=admin.site)
class LLMPromptAdmin(admin.ModelAdmin):
    list_display = ("id", "model", "applies_to", "active", "context_count", "role", "prompt_preview")
    list_filter = ("model", "applies_to", "active")
    search_fields = ("model", "applies_to", "role", "prompt")
    ordering = ("id", "active")
    actions = ["duplicate_prompt", "make_active"]

    fieldsets = (
        (None, {
            'fields': ('model', 'applies_to', 'role', 'prompt', 'active')
        }),
        ('Important Notes', {
            'description': (
                '<strong>For Prayer Requests:</strong> The prompt must include <code>{title}</code> and '
                '<code>{description}</code> placeholders where the prayer request content will be inserted. '
                'The prompt should instruct the LLM to return a JSON response with these fields: '
                '<code>"approved"</code>, <code>"reason"</code>, <code>"concerns"</code>, <code>"severity"</code>, '
                '<code>"requires_human_review"</code>, and <code>"suggested_action"</code>.<br><br>'
                '<strong style="color: #c00;">Important:</strong> If your prompt includes a JSON example, '
                'you must escape the curly braces by doubling them: use <code>{{</code> and <code>}}</code> '
                'instead of <code>{</code> and <code>}</code>. Otherwise, Python\'s string formatting will '
                'interpret them as placeholders and cause errors.<br><br>'
                '<strong>For Feasts:</strong> The prompt must instruct the LLM to return a JSON response '
                'with two fields: <code>"text"</code> (detailed explanation) and <code>"short_text"</code> '
                '(2-sentence summary). Example instruction: "Return your response as JSON with two fields: '
                '\\"short_text\\": A 2-sentence summary, and \\"text\\": A detailed explanation."<br><br>'
                '<strong>For Readings:</strong> The prompt should return plain text context for the Bible passage.'
            ),
            'fields': ()
        }),
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset.annotate(
            context_count=models.Count('readingcontext', distinct=True)
        )

    def context_count(self, obj):
        return obj.context_count
    context_count.short_description = "Contexts"
    context_count.admin_order_field = 'context_count'

    def prompt_preview(self, obj):
        return Truncator(obj.prompt).chars(100)

    prompt_preview.short_description = "Prompt Preview"

    def duplicate_prompt(self, request, queryset):
        """Create a copy of selected prompt and open it for editing."""
        if queryset.count() != 1:
            self.message_user(
                request,
                "Please select exactly one prompt to duplicate.",
                level=messages.ERROR
            )
            return

        prompt = queryset.first()
        # Create a new prompt with the same data
        new_prompt = LLMPrompt.objects.create(
            model=prompt.model,
            role=prompt.role,
            prompt=prompt.prompt,
            applies_to=prompt.applies_to,
            active=False  # Set as inactive by default
        )
        # Redirect to the change form for the new prompt
        self.message_user(
            request,
            f"Successfully duplicated prompt '{prompt.role}' for model '{prompt.model}'.",
        )
        return redirect(reverse('admin:hub_llmprompt_change', args=[new_prompt.id]))

    duplicate_prompt.short_description = "Duplicate selected prompt"

    def make_active(self, request, queryset):
        """Make the selected prompt active and deactivate others with same model and role."""
        if queryset.count() != 1:
            self.message_user(
                request,
                "Please select exactly one prompt to make active.",
                level=messages.ERROR
            )
            return

        prompt = queryset.first()
        if not can_activate(prompt.model):
            self.message_user(
                request,
                f"{prompt.model} is deprecated or retired; change the prompt's model before activating it.",
                level=messages.ERROR
            )
            return

        prompt.active = True
        try:
            prompt.clean()
        except ValidationError as exc:
            self.message_user(request, "; ".join(exc.messages), level=messages.ERROR)
            return

        # First, deactivate the current active prompt for this applies_to type
        current_active = LLMPrompt.objects.filter(
            active=True,
            applies_to=prompt.applies_to
        ).first()

        if current_active:
            current_active.active = False
            current_active.save()
            self.message_user(
                request,
                f"Deactivated previous active prompt '{current_active.role}' for {current_active.applies_to}.",
            )

        # Then activate the selected prompt
        prompt.active = True
        prompt.save()

        self.message_user(
            request,
            f"Successfully made prompt '{prompt.role}' for {prompt.applies_to} active.",
        )

    make_active.short_description = "Make selected prompt active"


@admin.register(ReadingContext, site=admin.site)
class ReadingContextAdmin(admin.ModelAdmin):
    list_display = (
        "reading",
        "prompt",
        "active",
        "thumbs_up",
        "thumbs_down",
        "time_of_generation",
        "text_preview",
    )
    list_display_links = (
        "reading",
        "prompt",
    )
    list_filter = ("active", "prompt__model", "reading__day__date")
    search_fields = ("text", "reading__book")
    ordering = ("-time_of_generation",)
    autocomplete_fields = ("reading", "prompt")
    readonly_fields = ("time_of_generation",)
    exclude = ("text",)  # Avoid duplicate with translation fields

    fieldsets = (
        (None, {
            'fields': ('reading', 'prompt', 'active', 'thumbs_up', 'thumbs_down', 'time_of_generation')
        }),
        ('Context Translations', {
            'fields': ('text_en', 'text_hy')
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "reading", "reading__day", "reading__day__church", "prompt"
        )

    def text_preview(self, obj):
        return Truncator(obj.text).chars(100)

    text_preview.short_description = "Text Preview"


@admin.register(Feast, site=admin.site)
class FeastAdmin(admin.ModelAdmin):
    list_display = (
        "icon_preview",
        "church_link",
        "__str__",
        "name",
        "observance_id",
        "designation",
    )
    list_display_links = (
        "church_link",
        "__str__",
    )
    list_filter = (
        "church",
        "designation",
        # Both fields the enrichment pipeline can silently leave empty, and neither is reachable
        # from the choice filter above. "Designation: empty" is the handful of rows the classifier
        # never landed on, which an editor sets by hand here; "Observance id: empty" is a row
        # nothing could key, which only ``remap_feast_names`` can repair.
        ("designation", admin.EmptyFieldListFilter),
        ("observance_id", admin.EmptyFieldListFilter),
    )
    search_fields = (
        "name", "name_en", "name_hy", "designation", "church__name", "observance_id",
    )
    ordering = ("church", "name")
    autocomplete_fields = ("icon",)
    actions = [
        "force_rematch_icon",
        "match_icon_if_missing",
        "force_regenerate_context",
        "regenerate_context_with_instructions",
    ]
    exclude = ("name",)  # Avoid duplicate with translation fields
    # ``observance_id`` is the engine's, not ours: it is half the uniqueness constraint, and
    # retyping it by hand would either collide with another row or silently re-point this one at a
    # different commemoration, carrying its context and icon along. ``remap_feast_names`` is what
    # changes it.
    readonly_fields = ("observance_id", "icon_preview", "icon_rematch_links")

    fieldsets = (
        (None, {
            'fields': ('church',)
        }),
        ('Identity', {
            'fields': ('observance_id',),
            'description': (
                "The published engine id this row is keyed by. Empty means nothing could resolve "
                "the row; run <code>manage.py remap_feast_names</code> to repair it."
            ),
        }),
        ('Classification', {
            'fields': ('designation',)
        }),
        ('Icon', {
            'fields': ('icon', 'icon_preview', 'icon_rematch_links')
        }),
        ('Translations', {
            'fields': ('name_en', 'name_hy')
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("church", "icon")

    @admin.display(description="Icon")
    def icon_preview(self, feast):
        icon = feast.icon if feast else None
        return admin_thumbnail(
            icon,
            sources=("cached_thumbnail_url", "thumbnail", "image"),
            link_source="image",
            alt=f"Icon for {feast.name}" if feast else "Feast icon",
            size="small",
            fallback="No icon",
        )

    def get_urls(self):
        """Add per-feast endpoints to trigger icon matching."""
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:pk>/rematch_icon_force/",
                self.admin_site.admin_view(self.rematch_icon_force_view),
                name="hub_feast_rematch_icon_force",
            ),
            path(
                "<int:pk>/rematch_icon_if_missing/",
                self.admin_site.admin_view(self.rematch_icon_if_missing_view),
                name="hub_feast_rematch_icon_if_missing",
            ),
            path(
                "regenerate_context_instructions/",
                self.admin_site.admin_view(self.regenerate_context_with_instructions_view),
                name="hub_feast_regenerate_context_instructions",
            ),
        ]
        return custom_urls + urls

    def icon_rematch_links(self, feast):
        """Render links to trigger icon matching for this feast in admin."""
        if not feast or not feast.pk:
            return "-"

        url_force = reverse("admin:hub_feast_rematch_icon_force", args=[feast.pk])
        url_if_missing = reverse(
            "admin:hub_feast_rematch_icon_if_missing", args=[feast.pk]
        )
        return format_html(
            '<a class="button" href="{}">Force re-match icon</a>&nbsp;'
            '<a class="button" href="{}">Match icon only if missing</a>',
            url_force,
            url_if_missing,
        )

    icon_rematch_links.short_description = "Icon matching"

    def _enqueue_icon_match_for_feast(self, request, feast, *, force: bool) -> bool:
        """
        Enqueue icon matching for a feast.

        Returns True if a Celery task was enqueued, False otherwise.
        """
        if force:
            if feast.icon_id is not None:
                feast.icon = None
                feast.save(update_fields=["icon"])
            match_icon_to_feast_task.delay(feast.id)
            return True

        # Only if missing
        if feast.icon_id is None:
            match_icon_to_feast_task.delay(feast.id)
            return True

        return False

    def rematch_icon_force_view(self, request, pk: int):
        try:
            feast = Feast.objects.select_related("church").get(pk=pk)
        except Feast.DoesNotExist as exc:
            raise Http404 from exc
        if not self.has_change_permission(request, obj=feast):
            raise PermissionDenied

        self._enqueue_icon_match_for_feast(request, feast, force=True)
        self.message_user(
            request,
            f"Enqueued icon re-match for feast {feast.id}.",
            level=messages.SUCCESS,
        )
        return redirect(reverse("admin:hub_feast_change", args=[feast.pk]))

    def rematch_icon_if_missing_view(self, request, pk: int):
        try:
            feast = Feast.objects.select_related("church").get(pk=pk)
        except Feast.DoesNotExist as exc:
            raise Http404 from exc
        if not self.has_change_permission(request, obj=feast):
            raise PermissionDenied

        enqueued = self._enqueue_icon_match_for_feast(request, feast, force=False)
        if enqueued:
            self.message_user(
                request,
                f"Enqueued icon match for feast {feast.id}.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"Feast {feast.id} already has an icon; nothing to do.",
                level=messages.WARNING,
            )
        return redirect(reverse("admin:hub_feast_change", args=[feast.pk]))

    def force_rematch_icon(self, request, queryset):
        """Clear current icon and enqueue icon matching for selected feasts."""
        enqueued = 0
        for feast in queryset:
            if self._enqueue_icon_match_for_feast(request, feast, force=True):
                enqueued += 1
        self.message_user(
            request,
            f"Enqueued forced icon re-match for {enqueued} feasts.",
            level=messages.SUCCESS,
        )

    force_rematch_icon.short_description = "Force re-match icon for selected feasts"

    def match_icon_if_missing(self, request, queryset):
        """Enqueue icon matching only for selected feasts missing an icon."""
        enqueued = 0
        skipped = 0
        for feast in queryset:
            if self._enqueue_icon_match_for_feast(request, feast, force=False):
                enqueued += 1
            else:
                skipped += 1
        self.message_user(
            request,
            f"Enqueued icon matching for {enqueued} feasts; skipped {skipped} (already had icon).",
            level=messages.SUCCESS,
        )

    match_icon_if_missing.short_description = (
        "Match icon only if missing for selected feasts"
    )

    def force_regenerate_context(self, request, queryset):
        """Force enqueues context regeneration for selected feasts."""
        queued = 0
        already_queued = 0
        unavailable = 0
        for feast in queryset:
            try:
                _, created = enqueue_feast_context_regeneration(
                    feast.id, actor_id=request.user.id
                )
            except FeastContextRegenerationUnavailable:
                unavailable += 1
            else:
                queued += int(created)
                already_queued += int(not created)
        self.message_user(
            request,
            (
                f"Queued forced regeneration for {queued} feasts; "
                f"{already_queued} already queued; {unavailable} unavailable."
            ),
        )

    force_regenerate_context.short_description = (
        "Force regenerate AI context for selected feasts"
    )

    def regenerate_context_with_instructions(self, request, queryset):
        """Redirect to intermediate page for providing improvement instructions."""
        selected = queryset.values_list('pk', flat=True)
        return redirect(
            f"{reverse('admin:hub_feast_regenerate_context_instructions')}?ids={','.join(str(pk) for pk in selected)}"
        )

    regenerate_context_with_instructions.short_description = (
        "Regenerate context with improvement instructions"
    )

    def regenerate_context_with_instructions_view(self, request):
        """View to handle regeneration with improvement instructions."""
        if not self.has_change_permission(request):
            raise PermissionDenied

        ids_param = request.GET.get('ids', '') or request.POST.get('ids', '')
        if not ids_param:
            self.message_user(
                request,
                "No feasts selected.",
                level=messages.ERROR
            )
            return redirect(reverse('admin:hub_feast_changelist'))

        feast_ids = [int(pk) for pk in ids_param.split(',') if pk.strip()]
        feasts = Feast.objects.filter(pk__in=feast_ids).select_related('church')

        if not feasts.exists():
            self.message_user(
                request,
                "No valid feasts found.",
                level=messages.ERROR
            )
            return redirect(reverse('admin:hub_feast_changelist'))

        if request.method == 'POST':
            improvement_instructions = request.POST.get('improvement_instructions', '').strip()
            if not improvement_instructions:
                self.message_user(
                    request,
                    "Please provide improvement instructions.",
                    level=messages.ERROR
                )
            else:
                queued = 0
                already_queued = 0
                unavailable = 0
                for feast in feasts:
                    try:
                        _, created = enqueue_feast_context_regeneration(
                            feast.id,
                            actor_id=request.user.id,
                            additional_instructions=improvement_instructions,
                        )
                    except FeastContextRegenerationUnavailable:
                        unavailable += 1
                    else:
                        queued += int(created)
                        already_queued += int(not created)
                self.message_user(
                    request,
                    (
                        f"Queued regeneration with instructions for {queued} feasts; "
                        f"{already_queued} already queued; {unavailable} unavailable."
                    ),
                    level=messages.SUCCESS,
                )
                return redirect(reverse('admin:hub_feast_changelist'))

        context = dict(
            self.admin_site.each_context(request),
            opts=Feast._meta,
            title="Regenerate Feast Context with Instructions",
            feasts=feasts,
            ids=ids_param,
        )

        return TemplateResponse(
            request,
            "admin/hub/feast/regenerate_context_instructions.html",
            context
        )

    @admin.display(description="Church", ordering="church__name")
    def church_link(self, feast):
        if not feast.church:
            return ""
        url = reverse("admin:hub_church_change", args=[feast.church.pk])
        return format_html('<a href="{}">{}</a>', url, feast.church.name)

@admin.register(FeastContext, site=admin.site)
class FeastContextAdmin(admin.ModelAdmin):
    list_display = (
        "feast",
        "version",
        "operation",
        "prompt",
        "active",
        "thumbs_up",
        "thumbs_down",
        "time_of_generation",
        "text_preview",
        "short_text_preview",
    )
    list_display_links = (
        "feast",
        "prompt",
    )
    list_filter = ("active", "prompt__model", "feast__church")
    search_fields = ("text", "short_text", "feast__name")
    ordering = ("-time_of_generation",)
    autocomplete_fields = ("feast", "prompt")
    readonly_fields = (
        "feast",
        "version",
        "operation",
        "created_by",
        "additional_instructions",
        "restored_from",
        "prompt",
        "active",
        "thumbs_up",
        "thumbs_down",
        "time_of_generation",
        "text_en",
        "text_hy",
        "short_text_en",
        "short_text_hy",
    )
    exclude = ("text", "short_text")  # Avoid duplicate with translation fields

    fieldsets = (
        (None, {
            'fields': (
                'feast', 'version', 'operation', 'created_by', 'additional_instructions',
                'restored_from', 'prompt', 'active', 'thumbs_up', 'thumbs_down',
                'time_of_generation',
            )
        }),
        ('Context Translations', {
            'description': (
                '<strong>Note:</strong> These contexts are auto-generated from the LLM prompt. '
                'The <code>text</code> field contains the detailed explanation, and <code>short_text</code> '
                'contains a 2-sentence summary. Both are generated in a single API call using JSON format.'
            ),
            'fields': ('text_en', 'text_hy', 'short_text_en', 'short_text_hy')
        }),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "feast", "feast__church", "prompt", "created_by", "restored_from"
        )

    def text_preview(self, obj):
        return Truncator(obj.text).chars(100)

    text_preview.short_description = "Text Preview"

    def short_text_preview(self, obj):
        return Truncator(obj.short_text).chars(50)

    short_text_preview.short_description = "Short Text Preview"


@admin.register(PatristicQuote, site=admin.site)
class PatristicQuoteAdmin(MarkdownxModelAdmin):
    """Admin interface for PatristicQuote model."""

    list_display = (
        'text_preview',
        'attribution',
        'church_links',
        'fast_links',
        'tag_list',
        'created_at'
    )
    list_filter = ('churches', 'fasts', 'tags', 'created_at', 'updated_at')
    search_fields = ('text', 'attribution')
    autocomplete_fields = ('churches', 'fasts')
    readonly_fields = ('created_at', 'updated_at')
    exclude = ('text', 'attribution')  # Avoid duplicate with translation fields

    fieldsets = (
        (None, {
            'fields': ('text_en', 'text_hy', 'attribution_en', 'attribution_hy')
        }),
        ('Organization', {
            'fields': ('churches', 'fasts', 'tags')
        }),
        ('Metadata', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        })
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            'churches', 'fasts', 'tags'
        )

    def text_preview(self, obj):
        """Display first 100 characters of the quote."""
        return Truncator(obj.text).chars(100)

    text_preview.short_description = 'Quote'

    def church_links(self, quote):
        """Display links to associated churches."""
        return _get_fk_links_url(quote.churches.all(), 'church')

    church_links.short_description = 'Churches'

    def fast_links(self, quote):
        """Display links to associated fasts."""
        if quote.fasts.exists():
            return _get_fk_links_url(quote.fasts.all(), 'fast')
        return '-'

    fast_links.short_description = 'Fasts'

    def tag_list(self, obj):
        """Display tags as comma-separated list."""
        return ', '.join(tag.name for tag in obj.tags.all())

    tag_list.short_description = 'Tags'


@admin.register(FastIntention, site=admin.site)
class FastIntentionAdmin(admin.ModelAdmin):
    list_display = ('user', 'fast', 'text_preview', 'is_public', 'is_active', 'updated_at')
    list_filter = ('is_public', 'is_active', 'fast', 'updated_at')
    search_fields = ('text', 'user__username', 'user__email', 'fast__name')
    readonly_fields = ('created_at', 'updated_at')
    autocomplete_fields = ('user', 'fast')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'fast')

    def text_preview(self, obj):
        if obj.text:
            return Truncator(obj.text).chars(50)
        return '(empty)'

    text_preview.short_description = 'Text'


@admin.register(BibleVerse, site=admin.site)
class BibleVerseAdmin(admin.ModelAdmin):
    list_display = ("version", "book", "chapter", "verse", "verse_preview")
    list_display_links = ("verse_preview",)
    list_filter = ("version", "book")
    search_fields = ("text",)
    ordering = ("version", "book", "chapter", "verse")
    list_per_page = 50

    def verse_preview(self, obj):
        return Truncator(obj.text).chars(80) if obj.text else "(empty)"

    verse_preview.short_description = "Text"


@admin.register(PassageText, site=admin.site)
class PassageTextAdmin(admin.ModelAdmin):
    """Retrieved Scripture text, one row per (passage, language).

    This is the whole retrieval cache: ~1,124 rows per language cover every date in the
    lectionary, for every year.  If the row count here starts tracking the size of the
    Reading table, passage keying has regressed.
    """

    list_display = (
        "passage_key", "language", "version", "fetched_at", "expired", "readings_served",
        "text_preview",
    )
    list_display_links = ("passage_key",)
    list_filter = ("language", "version")
    search_fields = ("passage_key", "text")
    ordering = ("passage_key", "language")
    readonly_fields = ("expired", "readings_served")
    list_per_page = 50

    def get_queryset(self, request):
        reading_counts = (
            Reading.objects.filter(passage_key=models.OuterRef("passage_key"))
            .order_by()
            .values("passage_key")
            .annotate(total=models.Count("*"))
            .values("total")
        )
        return super().get_queryset(request).annotate(
            _admin_readings_served=Coalesce(
                models.Subquery(reading_counts, output_field=models.IntegerField()),
                models.Value(0),
            )
        )

    @admin.display(boolean=True, description="Expired")
    def expired(self, obj):
        return obj.is_expired()

    @admin.display(description="Readings served", ordering="_admin_readings_served")
    def readings_served(self, obj):
        """How many reading rows this one retrieval covers -- the dedup factor, per row."""
        if hasattr(obj, "_admin_readings_served"):
            return obj._admin_readings_served
        return Reading.objects.filter(passage_key=obj.passage_key).count()

    @admin.display(description="Text")
    def text_preview(self, obj):
        return Truncator(obj.text).chars(80) if obj.text else "(empty)"



@admin.register(SocialIdentity, site=admin.site)
class SocialIdentityAdmin(admin.ModelAdmin):
    """Read-only view of linked Apple/Google sign-ins (issue #598).

    Identities are created only by verified sign-in or link requests. The
    encrypted Apple refresh token is never shown. Use the app's guarded unlink
    or account deletion; individual and bulk admin deletion are disabled.
    """

    list_display = ("id", "user", "provider", "email_is_private_relay", "has_apple_token", "created_at", "last_login_at")
    list_filter = ("provider", "email_is_private_relay")
    search_fields = ("user__email", "user__username", "user__id")
    raw_id_fields = ("user",)
    exclude = ("apple_refresh_token_encrypted",)
    readonly_fields = (
        "user",
        "provider",
        "provider_subject",
        "email_at_link",
        "email_is_private_relay",
        "has_apple_token",
        "last_login_at",
        "created_at",
        "updated_at",
    )

    @admin.display(boolean=True, description="Apple revocation token")
    def has_apple_token(self, obj):
        return obj.has_apple_refresh_token

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
