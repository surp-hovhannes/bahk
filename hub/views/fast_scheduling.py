"""Strict JSON endpoints for staff calendar changes."""

from datetime import date

from django.core.validators import URLValidator
from django.db import IntegrityError
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from hub.models import Fast
from hub.services.fast_scheduling import TEXT_FIELDS, Conflict, schedule, unschedule


def parse_date(value, field):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except (ValueError, TypeError):
        pass
    raise ValidationError({field: ["Expected a valid YYYY-MM-DD date."]})


class UnscheduleInput(serializers.Serializer):
    dry_run = serializers.BooleanField(default=False)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            errors = {key: ["Unknown field."] for key in data.keys() - self.fields.keys()}
            # DRF normally accepts strings and numbers for booleans and integers.
            for key, field in self.fields.items():
                if key not in data:
                    continue
                if isinstance(field, serializers.BooleanField) and type(data[key]) is not bool:
                    errors[key] = ["Expected a boolean."]
                if isinstance(field, serializers.IntegerField) and type(data[key]) is not int:
                    errors[key] = ["Expected an integer."]
            if errors:
                raise ValidationError(errors)
        return super().to_internal_value(data)


class ScheduleInput(UnscheduleInput):
    source_fast_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    year = serializers.IntegerField(min_value=2024, max_value=3000)
    dates = serializers.ListField(min_length=1, max_length=366)
    has_day_zero = serializers.BooleanField()
    culmination_feast_date = serializers.JSONField(allow_null=True)
    overrides = serializers.DictField(default=dict)

    def validate_overrides(self, overrides):
        for field, values in overrides.items():
            if field == "url":
                if values is not None:
                    if not isinstance(values, str) or "\x00" in values or len(values) > 2048:
                        raise ValidationError("url must be an HTTP or HTTPS URL of at most 2048 characters or null.")
                    URLValidator(schemes=["http", "https"])(values)
                continue
            if field not in TEXT_FIELDS:
                raise ValidationError(f"Unknown text field: {field}.")
            if not isinstance(values, dict) or not values or values.keys() - {"en", "hy"}:
                raise ValidationError(f"{field} requires en or hy values.")
            limit = Fast._meta.get_field(field).max_length
            for language, value in values.items():
                if not isinstance(value, str) or not value.strip() or "\x00" in value:
                    raise ValidationError(f"{field}.{language} must be non-blank text without null characters.")
                if limit and len(value) > limit:
                    raise ValidationError(f"{field}.{language} exceeds {limit} characters.")
        return overrides

    def validate(self, data):
        dates = sorted(parse_date(value, "dates") for value in data["dates"])
        if len(set(dates)) != len(dates):
            raise ValidationError({"dates": ["Dates must be unique."]})
        if (dates[-1] - dates[0]).days >= 366:
            raise ValidationError({"dates": ["The span must be less than 366 days."]})
        if dates[0].year != data["year"]:
            raise ValidationError({"year": ["Must match the earliest date."]})
        data["dates"] = dates
        if data["culmination_feast_date"] is not None:
            data["culmination_feast_date"] = parse_date(data["culmination_feast_date"], "culmination_feast_date")
        return data


class StaffCalendarView(APIView):
    permission_classes = [IsAdminUser]
    parser_classes = [JSONParser]

    def post(self, request, **kwargs):
        # DRF skips JSONParser for empty streams and supplies {} instead.
        if request.stream is None:
            raise ValidationError({"non_field_errors": ["A JSON body is required."]})
        body = self.serializer_class(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            result = self.operation(**kwargs, **body.validated_data)
        except Conflict as exc:
            return Response(exc.data, status=status.HTTP_409_CONFLICT)
        except IntegrityError:
            return Response(
                {"code": "integrity_conflict", "detail": "Calendar integrity conflict. No changes made."},
                status=status.HTTP_409_CONFLICT,
            )
        except Fast.DoesNotExist:
            if "fast_id" in kwargs:
                raise NotFound("Fast not found.")
            raise ValidationError({"source_fast_id": ["Source fast not found."]})
        return Response(result, status=200 if result["dry_run"] else self.success_status)


class ScheduleFastView(StaffCalendarView):
    serializer_class = ScheduleInput
    operation = staticmethod(schedule)
    success_status = status.HTTP_201_CREATED


class UnscheduleFastView(StaffCalendarView):
    serializer_class = UnscheduleInput
    operation = staticmethod(unschedule)
    success_status = status.HTTP_200_OK
