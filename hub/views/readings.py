"""Views for returning data pertaining to daily readings.

Reading references come from the offline ``armenian_lectionary`` engine; Armenian verse text is
served from the local ``BibleVerse`` corpus.
"""

import logging
from datetime import datetime

from django.conf import settings
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils.translation import activate, get_language_from_request
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from hub.models import Church, Reading
from hub.services.reading_text_service import (
    METERED_LANGUAGES,
    ensure_book_hy,
    fetch_passage_text,
    get_reading_text_fields,
    load_passage_texts,
    missing_passage_texts,
)
from hub.services.calendar_days import get_or_create_calendar_day
from hub.services.lectionary_service import get_daily_readings, persist_readings
from hub.tasks import fetch_missing_passage_texts_task, generate_reading_context_task
from hub.utils import get_user_profile_safe
from hub.services.church_selection import content_church

logger = logging.getLogger(__name__)


class GetDailyReadingsForDate(generics.GenericAPIView):
    """
    API view to provide daily Scripture readings from database along with link to read them.

    Permissions:
        - AllowAny: No authentication required

    Query Parameters:
        - date (str): Optional. The date to get the readings for in the format YYYY-MM-DD.

    Returns:
        - A JSON response with the following structure:
        {
            "date": "YYYY-MM-DD",
            "readings": [
                {
                    "id": 1,
                    "book": "Book Name",
                    "startChapter": 1,
                    "startVerse": 1,
                    "endChapter": 1,
                    "endVerse": 10,
                    "url": https://link.to.read.this.passage/,
                    "context": "AI-generated context text for the reading"
                    "context_thumbs_up": 10,
                    "context_thumbs_down": 2
                }
            ]
        }

    Example Response:
        {
            "date": "2024-03-11",
            "readings": [
                {
                    "id": 1,
                    "book": "Matthew",
                    "startChapter": 5,
                    "startVerse": 1,
                    "endChapter": 5,
                    "endVerse": 12,
                    "url": "https://catenabible.com/mt/5",
                    "context": "AI-generated context text for the reading",
                    "context_thumbs_up": 10,
                    "context_thumbs_down": 2
                },
                {
                    "id": 2,
                    "book": "Isaiah",
                    "startChapter": 55,
                    "startVerse": 1,
                    "endChapter": 55,
                    "endVerse": 13,
                    "url": "https://catenabible.com/is/55",
                    "context": "AI-generated context text for the reading",
                    "context_thumbs_up": 10,
                    "context_thumbs_down": 2
                }
            ]
        }
    """

    queryset = Reading.objects.all()

    def get(self, request, *args, **kwargs):
        date_format = "%Y-%m-%d"

        # Get and activate requested language
        lang = request.query_params.get('lang') or get_language_from_request(request) or 'en'
        activate(lang)

        if date_str := self.request.query_params.get(
            "date", datetime.today().strftime(date_format)
        ):
            try:
                date_obj = datetime.strptime(date_str, date_format).date()
            except ValueError:
                raise ValidationError(
                    "Invalid date format. Expected format: YYYY-MM-DD"
                )
        else:
            date_obj = datetime.today().date()

        if request.user.is_authenticated:
            profile = get_user_profile_safe(request.user)
            church = content_church(profile)
        else:
            church = Church.objects.get(pk=Church.get_default_pk())

        day = get_or_create_calendar_day(church, date_obj)

        # If no readings exist for the requested day/church, compute and persist them
        if not day.readings.exists():
            # import readings for this date into db (offline, from armenian_lectionary)
            readings = get_daily_readings(date_obj, church)
            persist_readings(day, readings)

        readings = list(day.readings.all())

        # One query for the whole response, regardless of how many readings the day has.
        # Text is keyed by passage, so a date never requested before still costs nothing
        # to serve as long as its passages have been retrieved for some other date.
        passage_keys = {r.passage_key for r in readings if r.passage_key}
        passage_texts = load_passage_texts(passage_keys)

        # Local corpus text belongs in the first response. Only metered network
        # retrieval leaves the request path (issue #506).
        missing = missing_passage_texts(readings, passage_texts)
        items = []
        stored_locally = False
        for key, (citation, langs) in missing.items():
            local_langs = sorted(set(langs) - set(METERED_LANGUAGES))
            metered_langs = sorted(set(langs) & set(METERED_LANGUAGES))
            if local_langs:
                results = fetch_passage_text(key, citation, langs=local_langs)
                stored_locally |= any(results.values())
            if metered_langs:
                items.append({"key": key, "citation": list(citation), "langs": metered_langs})
        if stored_locally:
            passage_texts = load_passage_texts(passage_keys)

        if items:
            try:
                fetch_missing_passage_texts_task.delay(items)
            except Exception:
                # An enqueue failure must not break the partial response: the weekly
                # refresh task still reaches these passages.
                logger.warning(
                    "Could not enqueue text fetch for %d passage(s) on %s; they stay "
                    "blank until the refresh task reaches them.",
                    len(items),
                    date_str,
                    exc_info=True,
                )

        # Older rows predate the lectionary engine supplying book_hy at creation.
        for reading_obj in readings:
            if not reading_obj.book_hy:
                ensure_book_hy(reading_obj)

        formatted_readings = []
        for reading in readings:
            # Get translated book name
            book_translated = getattr(reading, 'book_i18n', reading.book)

            # Check if context exists and has all translations
            active_context = reading.active_context
            if active_context is None:
                # No context at all, trigger generation for all languages
                logger.warning("No context found for reading %s", str(reading))
                logger.info("Enqueue context generation for reading %s (all languages)", reading.id)
                generate_reading_context_task.delay(reading.id)
                context_dict = {
                    "context": "",
                    "context_thumbs_up": 0,
                    "context_thumbs_down": 0,
                }
            else:
                # Get the requested language translation
                context_text = getattr(active_context, 'text_i18n', active_context.text)

                # Check if all languages have translations
                from django.conf import settings
                available_languages = getattr(settings, 'MODELTRANS_AVAILABLE_LANGUAGES', ['en', 'hy'])
                all_languages_present = True
                for available_lang in available_languages:
                    if available_lang == 'en':
                        lang_text = active_context.text
                    else:
                        lang_text = getattr(active_context, f'text_{available_lang}', None)

                    if not lang_text or not lang_text.strip():
                        all_languages_present = False
                        break

                # If any translation is missing, trigger generation for all languages
                if not all_languages_present:
                    logger.info(
                        "Context translations missing for reading %s, enqueuing generation for all languages",
                        reading.id
                    )
                    generate_reading_context_task.delay(reading.id)

                context_dict = {
                    "context": context_text or "",
                    "context_thumbs_up": active_context.thumbs_up,
                    "context_thumbs_down": active_context.thumbs_down,
                }

            formatted_readings.append(
                {
                    "id": reading.id,
                    "book": book_translated,
                    "startChapter": reading.start_chapter,
                    "startVerse": reading.start_verse,
                    "endChapter": reading.end_chapter,
                    "endVerse": reading.end_verse,
                    "url": reading.create_url(),
                    **get_reading_text_fields(reading, lang, passage_texts=passage_texts),
                    **context_dict,
                }
            )

        response_data = {
            "date": date_str,
            "readings": formatted_readings,
        }

        return Response(response_data)


# New Feedback view
class ReadingContextFeedbackView(APIView):
    """
    API view to handle user feedback (thumbs up / thumbs down) for the AI-generated
    context text of a `Reading`.

    Permissions:
        - AllowAny (adjust as needed, e.g. `IsAuthenticated` if you only want
          logged-in users to submit feedback)

    Path Parameters (URL):
        pk (int): Primary key of the `Reading` object.

    Request Body (JSON):
        {
            "feedback_type": "up"   # valid values: "up" or "down"
        }

    Behaviour:
        • If `feedback_type` == "up" – increments `context_thumbs_up`.
        • If `feedback_type` == "down" – increments `context_thumbs_down`.
        • When downs reach the configurable threshold
          (`settings.READING_CONTEXT_REGENERATION_THRESHOLD`, default **5**)
          a new Celery task (`generate_reading_context_task`) is enqueued to
          regenerate the context.  Vote counters remain stored so front-end can
          still display them until the new context is generated (the task will
          reset counts on success).

    Responses:
        200 OK – JSON object `{ "status": "success", "regenerate": bool }`
                  where `regenerate` is *true* only when regeneration is
                  triggered (on a down-vote).
        400 Bad Request – when an invalid `feedback_type` is supplied.
        404 Not Found – when the supplied `pk` does not correspond to a Reading.
    """

    def post(self, request, pk):
        reading = get_object_or_404(Reading, pk=pk)
        active_context = reading.active_context

        # Check if active context exists
        if active_context is None:
            # Trigger context generation if not already in progress
            generate_reading_context_task.delay(reading.id)
            return Response(
                {
                    "status": "error",
                    "message": "No context available for this reading. Context generation has been queued."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        feedback_type = request.data.get("feedback_type")
        if feedback_type == "up":
            active_context.__class__.objects.filter(pk=active_context.pk).update(
                thumbs_up=F("thumbs_up") + 1
            )
            return Response({"status": "success", "regenerate": False})
        elif feedback_type == "down":
            active_context.__class__.objects.filter(pk=active_context.pk).update(
                thumbs_down=F("thumbs_down") + 1
            )
            active_context.refresh_from_db(fields=["thumbs_down"])
            threshold = getattr(settings, "READING_CONTEXT_REGENERATION_THRESHOLD", 5)
            regenerate = False
            if active_context.thumbs_down == threshold:
                from moderation.notifications import notify
                from django.db import transaction as moderation_transaction
                moderation_transaction.on_commit(lambda: notify("reading", active_context.pk))
            if active_context.thumbs_down >= threshold:
                regenerate = True
                # Force regeneration via Celery task
                generate_reading_context_task.delay(reading.id, force_regeneration=True)
            return Response({"status": "success", "regenerate": regenerate})
        else:
            return Response(
                {"status": "error", "message": "Invalid feedback type"},
                status=status.HTTP_400_BAD_REQUEST,
            )
