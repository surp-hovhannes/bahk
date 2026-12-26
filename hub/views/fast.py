from rest_framework import generics, permissions
from ..constants import NUMBER_PARTICIPANTS_TO_SHOW_WEB
from ..models import (
    Fast, Profile, Day, FastParticipantMap, FastIntention
)
from ..serializers import (
    FastSerializer, JoinFastSerializer, ParticipantSerializer, FastStatsSerializer,
    FastParticipantMapSerializer, FastIntentionSerializer
)
from .mixins import ChurchContextMixin, TimezoneMixin, request_church
from rest_framework.renderers import JSONRenderer
from hub.renderers import ChurchListBrowsableAPIRenderer
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
import datetime
from uuid import uuid4
from rest_framework import views, response, status
import logging
import pytz
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from django.conf import settings
from django.core.cache import cache
from django.utils.encoding import force_str
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Q, Count, Min, Max, Sum, Exists, OuterRef, Subquery
from rest_framework.pagination import LimitOffsetPagination
from ..utils import invalidate_fast_participants_cache, invalidate_fast_stats_cache, shuffled_fast_participants
from functools import wraps
from hub.tasks import generate_participant_map, tag_intention_prayers
from better_profanity import profanity
import sentry_sdk


CACHE_TTL = getattr(settings, 'CACHE_MIDDLEWARE_SECONDS', 60 * 15)  # 15 minutes default

def get_cache_key(prefix, *args):
    """Generate a cache key with the given prefix and arguments."""
    return f"bahk:{prefix}:{'_'.join(force_str(arg) for arg in args)}"


def date_id_namespace_key(church_id):
    return get_cache_key('fast_date_id_namespace', church_id)


def date_id_cache_key(prefix, church_id, date_str, zone):
    # Capture once before querying. A late write after invalidation stays in
    # the old namespace. A fresh UUID also prevents reuse after eviction.
    namespace = cache.get_or_set(date_id_namespace_key(church_id), uuid4, timeout=None)
    return get_cache_key(prefix, church_id, namespace, date_str, zone)


class FastListView(ChurchContextMixin, TimezoneMixin, generics.ListAPIView):
    """
    API view to list all fasts for a specific church within a configurable date range.

    This view inherits from `ChurchContextMixin`, which determines the church based on the user's profile 
    if authenticated, or a `church_id` query parameter if unauthenticated. The fasts are filtered based on the 
    determined church and a date range (i.e., a fast is included if *any* of its days fall within the date range).

    Inherits:
        - ChurchContextMixin: Provides the church context for filtering.
        - TimezoneMixin: Provides the timezone context for serializers.
        - ListAPIView: Standard DRF view for listing model instances.

    Permissions:
        - AllowAny: Any user, authenticated or not, can access this view.
    
    Query Parameters:
        - start_date: Optional. Start date in YYYY-MM-DD format. Defaults to 6 months ago.
        - end_date: Optional. End date in YYYY-MM-DD format. Defaults to 6 months in future.
        - tz: Optional. Timezone offset from UTC in the IANA format (e.g., America/New_York).
        - church_id: Required for anonymous callers; missing, malformed, or unknown IDs return 400.
    
    Returns:
        - A list of fasts filtered by:
            - church context
            - date range (defaults to ±6 months from current date if no parameters provided)
        - Results are distinct and unpaginated
    """
    serializer_class = FastSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None
    renderer_classes = [JSONRenderer, ChurchListBrowsableAPIRenderer]

    def get_church_participant_count(self, church_id):
        """Get the total number of participants across all fasts for this church."""
        count_key = f'church_{church_id}_participant_count'
        count = cache.get(count_key)
        
        if count is None:
            # Calculate the sum of participants across all fasts for this church
            count = Fast.objects.filter(
                church_id=church_id
            ).annotate(
                participant_count=Count('profiles', distinct=True)
            ).aggregate(
                total=Sum('participant_count')
            )['total'] or 0
            
            # Cache this count for 10 minutes
            cache.set(count_key, count, timeout=600)
            
        return count

    def get_cache_key(self, church_id, start_date, end_date, tz):
        """Generate a cache key that includes the participant count."""
        # Get current participant count
        participant_count = self.get_church_participant_count(church_id)
        
        # Include the count in the cache key
        return f'fast_list_qs:{church_id}:{start_date}:{end_date}:{tz}:{participant_count}'

    def get_queryset(self):
        church = self.get_church()
        tz = self.get_timezone()
        today = timezone.localdate(timezone=tz)
        
        # Default date range (±6 months)
        default_start = today - datetime.timedelta(days=180)
        default_end = today + datetime.timedelta(days=180)

        # Parse date strings properly
        start_date = default_start
        end_date = default_end

        start_date_str = self.request.query_params.get('start_date')
        end_date_str = self.request.query_params.get('end_date')

        if start_date_str:
            try:
                start_date = datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
            except ValueError:
                pass

        if end_date_str:
            try:
                end_date = datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
            except ValueError:
                pass

        # Generate cache key
        cache_key = self.get_cache_key(
            church.id,
            start_date.isoformat(),
            end_date.isoformat(),
            str(tz)
        )

        # Try to get from cache
        cached_queryset = cache.get(cache_key)
        if cached_queryset is not None:
            return cached_queryset

        # Use subquery for date filter instead of a JOIN to avoid
        # a double-join to hub_day (one for annotations, one for filter).
        # The original .filter(days__date__gte=...) creates an INNER JOIN,
        # which with the annotations' LEFT JOIN causes a Cartesian explosion.
        days_in_range = Day.objects.filter(
            fast=OuterRef('pk'),
            date__gte=start_date,
            date__lte=end_date
        )

        # Pre-compute next_fast_date as a subquery to eliminate N+1
        # in the serializer's get_next_fast_date()
        next_day_subq = Day.objects.filter(
            fast=OuterRef('pk'),
            date__gte=today
        ).order_by('date').values('date')[:1]

        # If not in cache, generate queryset
        queryset = Fast.objects.annotate(
            participant_count=Count('profiles', distinct=True),
            total_days=Count('days', distinct=True),
            start_date=Min('days__date'),
            end_date=Max('days__date'),
            current_day_count=Count(
                'days',
                filter=Q(days__date__lte=today),
                distinct=True
            ),
            next_fast_date=Subquery(next_day_subq)
        ).filter(
            Exists(days_in_range),
            church=church,
        ).select_related(
            'church'
        )

        # Cache the queryset for 10 minutes
        cache.set(cache_key, queryset, timeout=600)  # 10 minutes
        return queryset

    def invalidate_cache(self, church_id):
        """Invalidate all cached lists for a given church."""
        # Invalidate the participant count cache
        cache.delete(f'church_{church_id}_participant_count')
        
        # Then find and delete any queryset caches
        pattern = f'fast_list_qs:{church_id}:*'
        if hasattr(cache, 'keys'):
            # Redis backend supports pattern matching
            keys = cache.keys(pattern)
            if keys:
                cache.delete_many(keys)
        # On LocMemCache, the TTL will expire stale entries naturally


@method_decorator(vary_on_headers('Authorization'), name='dispatch')
class FastDetailView(TimezoneMixin, generics.RetrieveAPIView):
    """
    API view to retrieve detailed information about a specific fast.

    This view allows authenticated users to retrieve the details of a specific fast by its ID.
    The response is cached for 15 minutes to improve performance, with separate cache entries
    for authenticated and unauthenticated users to prevent data leakage.

    Cache keys are generated based on:
    - Fast ID
    - User authentication status
    - Timezone
    
    Cache invalidation should occur when:
    - The fast is updated
    - A user joins/leaves the fast
    - The fast's church information changes

    Inherits:
        - TimezoneMixin: Provides the timezone context for serializers.
        - RetrieveAPIView: Standard DRF view for retrieving a single model instance by ID.

    Permissions:
        - AllowAny: Any user can access this view.

    Query Parameters:
        - tz: Optional. Timezone offset from UTC in the IANA format (e.g., America/New_York).
        - lang: Optional. Language code for translations (e.g., en, hy). Defaults to 'en'.
    
    Returns:
        - Details of the requested fast.
    """
    serializer_class = FastSerializer
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        return Fast.objects.all().select_related('church')

    def get_object(self):
        # Return the model instance as expected by DRF
        return super().get_object()

    def retrieve(self, request, *args, **kwargs):
        # Generate cache key using the fast ID, auth status, and timezone
        is_authenticated = request.user.is_authenticated
        lang = request.query_params.get('lang') or 'en'
        # Include user id when authenticated to prevent per-user fields (e.g., joined) from leaking
        auth_segment = f"user:{request.user.id}" if is_authenticated else 'anon'
        cache_key = get_cache_key(
            'fast_detail',
            self.kwargs['pk'],
            auth_segment,
            self.get_timezone().zone,
            lang
        )
        
        # Try to get serialized data from cache
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return response.Response(cached_data)
        
        # If not in cache, get the response from the parent class
        response_data = super().retrieve(request, *args, **kwargs)
        
        # Cache the serialized data
        cache.set(cache_key, response_data.data, CACHE_TTL)
        
        return response_data


@method_decorator(cache_page(CACHE_TTL), name='dispatch')
@method_decorator(vary_on_headers('Authorization'), name='dispatch')
class FastByDateView(ChurchContextMixin, TimezoneMixin, generics.ListAPIView):
    """
    API view to list fasts based on a specific date or the current date.

    This view inherits from `ChurchContextMixin`, which determines the church context. The fasts are filtered 
    by the church and the specified date. If no date is provided, the current date is used.

    Inherits:
        - ChurchContextMixin: Provides the church context for filtering.
        - TimezoneMixin: Provides the timezone context for serializers.
        - ListAPIView: Standard DRF view for listing model instances.

    Permissions:
        - AllowAny: Any user, authenticated or not, can access this view.

    Query Parameters:
        - date: Optional. A string representing the date in `yyyy-mm-dd` format.
        - tz: Optional. A string representing the timezone offset from UTC in the IANA format (e.g., America/New_York).
        - church_id: Optional. A string representing the church id. Required if unauthenticated.

    Returns:
        - A list of fasts filtered by the church and date context.
    """
    renderer_classes = [JSONRenderer, ChurchListBrowsableAPIRenderer]
    serializer_class = FastSerializer
    permission_classes = [permissions.AllowAny]  # Allow any user to access this view

    def get_queryset(self):
        church = self.get_church()
        date_str = self.request.query_params.get('date')
        tz = self.get_timezone()
        
        # Generate cache key
        cache_key = date_id_cache_key('fast_by_date', church.id, date_str, tz.zone)
        
        # Try to get serialized data from cache
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            # If found in cache, filter the queryset by the cached IDs
            return Fast.objects.filter(id__in=cached_data)

        if date_str:
            try:
                target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                raise ValidationError("Invalid date format. Expected format: yyyy-mm-dd.")
        else:
            target_date = timezone.localdate(timezone=tz)

        # Optimize queryset with select_related and prefetch_related
        queryset = Fast.objects.annotate(
            participant_count=Count('profiles', distinct=True),
            total_days=Count('days', distinct=True),
            start_date=Min('days__date'),
            end_date=Max('days__date'),
            current_day_count=Count(
                'days',
                filter=Q(days__date__lte=target_date),
                distinct=True
            )
        ).filter(
            church=church,
            days__date=target_date
        ).select_related(
            'church'
        )

        # Cache the list of Fast IDs instead of the queryset
        fast_ids = list(queryset.values_list('id', flat=True))
        cache.set(cache_key, fast_ids, CACHE_TTL)

        return queryset


@method_decorator(cache_page(CACHE_TTL), name='dispatch')
@method_decorator(vary_on_headers('Authorization'), name='dispatch')
class FastByFeastDateView(ChurchContextMixin, TimezoneMixin, generics.ListAPIView):
    """
    API view to list fasts based on their culmination feast date.

    This view inherits from `ChurchContextMixin`, which determines the church context. The fasts are filtered 
    by the church and the specified culmination feast date.

    Inherits:
        - ChurchContextMixin: Provides the church context for filtering.
        - TimezoneMixin: Provides the timezone context for serializers.
        - ListAPIView: Standard DRF view for listing model instances.

    Permissions:
        - AllowAny: Any user, authenticated or not, can access this view.

    Query Parameters:
        - date: Required. A string representing the feast date in `yyyy-mm-dd` format.
        - tz: Optional. A string representing the timezone offset from UTC in the IANA format (e.g., America/New_York).
        - church_id: Optional. A string representing the church id. Required if unauthenticated.

    Returns:
        - A list of fasts filtered by the church and culmination feast date.
    """
    renderer_classes = [JSONRenderer, ChurchListBrowsableAPIRenderer]
    serializer_class = FastSerializer
    permission_classes = [permissions.AllowAny]  # Allow any user to access this view

    def get_queryset(self):
        church = self.get_church()
        date_str = self.request.query_params.get('date')
        tz = self.get_timezone()
        
        if not date_str:
            raise ValidationError("date query parameter is required.")
        
        # Generate cache key
        cache_key = date_id_cache_key('fast_by_feast_date', church.id, date_str, tz.zone)
        
        # Try to get serialized data from cache
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            # If found in cache, filter the queryset by the cached IDs
            return Fast.objects.filter(id__in=cached_data)

        try:
            feast_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            raise ValidationError("Invalid date format. Expected format: yyyy-mm-dd.")

        # Get current date for annotations
        today = timezone.localdate(timezone=tz)

        # Optimize queryset with select_related and prefetch_related
        queryset = Fast.objects.annotate(
            participant_count=Count('profiles', distinct=True),
            total_days=Count('days', distinct=True),
            start_date=Min('days__date'),
            end_date=Max('days__date'),
            current_day_count=Count(
                'days',
                filter=Q(days__date__lte=today),
                distinct=True
            )
        ).filter(
            church=church,
            culmination_feast_date=feast_date
        ).select_related(
            'church'
        )

        # Cache the list of Fast IDs instead of the queryset
        fast_ids = list(queryset.values_list('id', flat=True))
        cache.set(cache_key, fast_ids, CACHE_TTL)

        return queryset


class JoinFastView(generics.UpdateAPIView):
    """
    API view for a user to join a specific fast.

    This view allows an authenticated user to join a fast by adding the fast to their profile.
    The fast is specified by its ID in the request data.

    Inherits:
        - UpdateAPIView: Standard DRF view for updating a model instance.

    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.

    Request Data:
        - fast_id: The ID of the fast to join.

    Returns:
        - The updated user profile with the new fast added.
    """
    serializer_class = JoinFastSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user.profile

    def update(self, request, *args, **kwargs):
        """Override update to add validation before performing the update."""
        fast_id = request.data.get('fast_id')
        
        # Validate fast_id is provided
        if not fast_id:
            return response.Response(
                {"detail": "fast_id is required."}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Check if fast exists
        try:
            fast = Fast.objects.get(id=fast_id)
        except Fast.DoesNotExist:
            return response.Response(
                {"detail": "Fast not found."}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Check if user is already part of this fast
        profile = self.get_object()
        if fast in profile.fasts.all():
            return response.Response(
                {"detail": "You are already part of this fast."}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Store fast for use in perform_update
        self._fast = fast
        
        # Call parent update method which will call perform_update
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        """Perform the actual update and invalidate caches."""
        profile = self.get_object()

        # Unschedule locks the same row before checking for participants.
        with transaction.atomic():
            try:
                fast = Fast.objects.select_for_update().get(pk=self._fast.pk)
            except Fast.DoesNotExist:
                raise NotFound("Fast not found.") from None
            profile.fasts.add(fast)
        serializer.save()
        
        # Handle intention
        intention_text = self.request.data.get('intention_text', '').strip()
        intention_is_public = self.request.data.get('intention_is_public', False)
        
        # Check for soft-kept intention and reactivate or create new
        if intention_text or intention_is_public:
            # Try to reactivate a soft-kept intention
            soft_kept = FastIntention.objects.filter(
                user=self.request.user,
                fast=fast,
                is_active=False
            ).first()
            if soft_kept:
                soft_kept.is_active = True
                if intention_text and intention_text != soft_kept.text:
                    soft_kept.text = intention_text
                    soft_kept.matched_tags = None
                if 'intention_is_public' in self.request.data:
                    soft_kept.is_public = intention_is_public
                soft_kept.save()
            else:
                FastIntention.objects.create(
                    user=self.request.user,
                    fast=fast,
                    text=intention_text,
                    is_public=intention_is_public,
                    is_active=True,
                )
        else:
            # Reactivate soft-kept intention if exists (no text provided)
            soft_kept = FastIntention.objects.filter(
                user=self.request.user,
                fast=fast,
                is_active=False
            ).first()
            if soft_kept:
                soft_kept.is_active = True
                soft_kept.save()
        
        # Invalidate the participant list cache for this fast
        invalidate_fast_participants_cache(fast.id)
        
        # Invalidate the stats cache for this user
        invalidate_fast_stats_cache(self.request.user)
        
        # Invalidate fast list caches for this church
        FastListView().invalidate_cache(fast.church_id)

        # LLM-tag the intention text for prayer recommendations
        intention = FastIntention.objects.filter(
            user=self.request.user, fast=fast, is_active=True
        ).first()
        if intention and intention.text.strip():
            tag_intention_prayers.delay(intention.id)


class LeaveFastView(generics.UpdateAPIView):
    """
    API view for a user to leave a specific fast.

    This view allows an authenticated user to leave a fast by removing the fast from their profile.
    The fast is specified by its ID in the request data.

    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.

    Request Data:
        - fast_id: The ID of the fast to leave.

    Returns:
        - A success message or an error message if the user is not part of the fast.
    """
    serializer_class = JoinFastSerializer  # You can reuse the JoinFastSerializer if it works for this
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user.profile

    def update(self, request, *args, **kwargs):
        """Override update to add validation before performing the update."""
        fast_id = request.data.get('fast_id')
        
        # Validate fast_id is provided
        if not fast_id:
            return response.Response(
                {"detail": "fast_id is required."}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Check if fast exists
        try:
            fast = Fast.objects.get(id=fast_id)
        except Fast.DoesNotExist:
            return response.Response(
                {"detail": "Fast not found."}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Check if user is part of this fast
        profile = self.get_object()
        if fast not in profile.fasts.all():
            return response.Response(
                {"detail": "You are not part of this fast."}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        self._fast = fast
        self.perform_update(None)

        # Override the default response with a custom success message
        return response.Response(
            {"detail": "Successfully left the fast."},
            status=status.HTTP_200_OK
        )

    def perform_update(self, serializer):
        """Perform the actual update and invalidate caches."""
        fast = self._fast
        profile = self.get_object()
        
        # Remove user from fast
        profile.fasts.remove(fast)
        if serializer is not None:
            serializer.save()
        
        # Soft-keep intention (mark inactive)
        FastIntention.objects.filter(
            user=self.request.user,
            fast=fast,
            is_active=True
        ).update(is_active=False)
        
        # Invalidate the participant list cache for this fast
        invalidate_fast_participants_cache(fast.id)
        
        # Invalidate the stats cache for this user
        invalidate_fast_stats_cache(self.request.user)
        
        # Invalidate fast list caches for this church
        FastListView().invalidate_cache(fast.church_id)


def vary_on_query_params(*params):
    """
    Decorator that varies the cache based on specific query parameters.
    This ensures different cache entries for different parameter values.
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(self, request, *args, **kwargs):
            # Extract query params and add them to QUERY_STRING 
            # for cache middleware to use in cache key
            if request and hasattr(request, 'query_params'):
                query_params = []
                for param in params:
                    value = request.query_params.get(param)
                    if value:
                        query_params.append(f"{param}={value}")
                
                # Create a custom query string for the cache key
                query_string = "&".join(query_params)
                request.META['QUERY_STRING'] = query_string
            
            # Make sure to pass all arguments through correctly
            return view_func(self, request, *args, **kwargs)
        return _wrapped_view
    return decorator


def _hydrate_intentions(fast, profiles):
    """Attach intentions to profile objects to avoid N+1 queries.
    
    Sets `_intention` attribute on each profile object with the active
    FastIntention for the given fast, or None if no active intention exists.
    """
    profile_ids = [p.id for p in profiles]
    if not profile_ids:
        return
    
    # Fetch all relevant intentions for these profiles in this fast
    intentions = FastIntention.objects.filter(
        fast=fast,
        user__profile__id__in=profile_ids,
        is_active=True,
        is_public=True,
    ).select_related('user')
    
    # Build lookup by user_id
    intention_map = {i.user_id: i for i in intentions}
    
    # Attach to each profile
    for profile in profiles:
        profile._intention = intention_map.get(profile.user_id)


class FastParticipantsView(views.APIView):
    """
    API view to retrieve participants of a specific fast.

    This view returns a list of up to 6 participants in the fast identified by the `fast_id` provided in the URL.
    It includes participant profile data such as username, profile image, and location.

    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.
    
    URL Parameters:
        - fast_id: The ID of the fast for which to retrieve the participants.
        - limit: Optional. A number to limit the number of participants to return. Defaults to 6.

    Returns:
        - A list of participant profiles for the specified fast.
    """
    permission_classes = [permissions.IsAuthenticated]

    @method_decorator(cache_page(60 * 10))  # Cache for 10 minutes
    @method_decorator(vary_on_headers('Authorization'))
    @vary_on_query_params('limit') 
    def get(self, request, fast_id):
        # Try to get fast from cache first
        cache_key = get_cache_key('fast_participants_simple_view', fast_id)
        fast = cache.get(cache_key)
        
        if not fast:
            # If not in cache, get from database and cache it
            fast = get_object_or_404(Fast, id=fast_id)
            cache.set(cache_key, fast, CACHE_TTL)

        limit = request.query_params.get('limit', NUMBER_PARTICIPANTS_TO_SHOW_WEB)
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            limit = NUMBER_PARTICIPANTS_TO_SHOW_WEB

        # Optimized query with select_related and prefetch_related
        other_participants = shuffled_fast_participants(
            fast.id,
            fast.profiles.select_related('user'),  # For email/username
        )[:limit]

        # Hydrate intentions to avoid N+1
        _hydrate_intentions(fast, other_participants)
            
        serialized_participants = ParticipantSerializer(
            other_participants, 
            many=True, 
            context={'request': request, 'fast_id': fast.id}
        )
        return response.Response(serialized_participants.data)


@method_decorator(cache_page(60 * 10), name='dispatch')  # Cache for 10 minutes
@method_decorator(vary_on_headers('Authorization'), name='dispatch')
class PaginatedFastParticipantsView(generics.ListAPIView):
    """
    API view to retrieve paginated participants of a specific fast.

    This view returns a paginated list of participants in the fast identified by the `fast_id` 
    provided in the URL. It includes participant profile data such as username, profile image, 
    and location. Results are paginated using LimitOffsetPagination.

    Inherits:
        - ListAPIView: A DRF view that provides GET functionality with built-in pagination.

    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.
    
    URL Parameters:
        - fast_id: The ID of the fast for which to retrieve the participants.
        - limit: Optional. Number of results to return per page. Defaults to settings.PAGE_SIZE (10).
        - offset: Optional. The initial index from which to return the results. Defaults to 0.

    Returns:
        - A paginated response with:
            - count: Total number of participants 
            - next: URL to next page (if applicable)
            - previous: URL to previous page (if applicable)
            - results: List of participant profiles for the current page
    """
    serializer_class = ParticipantSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = LimitOffsetPagination
    
    def get_queryset(self):
        """
        Optimized queryset that:
        1. Uses get_object_or_404 for cleaner 404 handling
        2. Prefetches related fields needed by serializer
        3. Orders results consistently
        4. Caches the fast lookup
        """
        fast_id = self.kwargs.get('fast_id')
        
        # Try to get fast from cache first
        cache_key = get_cache_key('fast_participants_view', fast_id)
        fast = cache.get(cache_key)
        
        if not fast:
            # If not in cache, get from database and cache it
            fast = get_object_or_404(Fast, id=fast_id)
            cache.set(cache_key, fast, CACHE_TTL)
        
        # Daily, stable shuffle: profile order changes between days while
        # remaining consistent for offset pagination within a day.
        self.fast = fast
        return shuffled_fast_participants(
            fast.id,
            fast.profiles.select_related('user'),  # For email/username
        )
    
    def get_serializer_context(self):
        """Add request to serializer context for thumbnail URL generation"""
        context = super().get_serializer_context()
        context['request'] = self.request
        context['fast_id'] = self.kwargs.get('fast_id')
        return context
    
    def paginate_queryset(self, queryset):
        """Override to add count caching for pagination performance"""
        fast_id = self.kwargs.get('fast_id')
        count_cache_key = get_cache_key('fast_participants_count', fast_id)
        cached_count = cache.get(count_cache_key)
        
        if cached_count is not None and hasattr(self.paginator, 'count'):
            # If count is cached, use it directly to avoid COUNT(*) query
            self.paginator.count = cached_count
            result = super().paginate_queryset(queryset)
        else:
            # Get paginated results normally (will perform COUNT(*))
            result = super().paginate_queryset(queryset)

            # Cache the count for future requests if it was calculated
            if hasattr(self.paginator, 'count'):
                cache.set(count_cache_key, self.paginator.count, CACHE_TTL)

        if result is not None:
            _hydrate_intentions(self.fast, result)

        return result


class FastStatsView(views.APIView):
    """
    API view to retrieve statistics about users fasting participation

    This view returns statistics about the specified user's fasting participation.
    
    Caching:
        - Cached for 15 minutes per user with user-specific cache key
        - Cache is invalidated when:
          * User joins or leaves a fast
          * User uses a checklist
        - Uses manual caching with predictable cache key: bahk:fast_stats:{user_id}

    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.

    Returns:
        - Array of fast ids that the user has joined
        - Total number of fasts the user has joined
        - Total number of fast days the user has participated in
        - Number of completed fasts
        - Number of checklist uses
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        # Use user-specific cache key for reliable invalidation
        cache_key = f"bahk:fast_stats:{request.user.id}"
        
        # Try to get cached data
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return response.Response(cached_data)
        
        user_profile = request.user.profile
        
        # Get user's timezone for accurate date calculations
        user_tz = pytz.timezone(user_profile.timezone) if user_profile.timezone else pytz.UTC
        
        optimized_profile = Profile.objects.select_related('user', 'church').get(id=user_profile.id)
        
        # Pass timezone in context for date filtering
        serialized_stats = FastStatsSerializer(optimized_profile, context={'tz': user_tz})
        data = serialized_stats.data
        
        # Cache the result for 15 minutes
        cache.set(cache_key, data, CACHE_TTL)
        
        return response.Response(data)


class FastOnDate(views.APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        if request.user.is_authenticated:
            fast = _get_fast_for_user_on_date(request)
            return response.Response(FastSerializer(fast, context={'request': request}).data)
        else:
            fast = _get_fast_on_date(request)
            return response.Response(FastSerializer(fast, context={'request': request}).data)


class FastOnDateWithoutUser(views.APIView):
    """Returns fast data on the date specified in query params (`?date=<YYYYMMDD or YYYY-MM-DD>`).
    
    If no date provided, defaults to today. If there is no fast on the given date, or the date string provided is
    invalid or malformed, the response will contain no fast information.

    Anonymous callers must supply church_id; missing, malformed, or unknown IDs
    return 400. Without an explicit ID, authenticated callers use their profile's
    church context.
    """

    def get(self, request):
        fast = _get_fast_on_date(request)
        return response.Response(FastSerializer(fast, context={'request': request}).data)
    

def _get_fast_for_user_on_date(request):
    """Returns the fast that the user is participating in on a given day."""
    user = request.user
    date_str = request.query_params.get("date")
    if date_str is None:
        # get today by default
        date = datetime.date.today()
    else:
        date = _parse_date_str(date_str)

    return _get_user_fast_on_date(user, date)


def _get_user_fast_on_date(user, date):
    """Given user, gets fast that the user is participating in on a given day."""
    # there should not be multiple fasts per day, but in case of bug, return last created
    return Fast.objects.filter(
        profiles__user=user, 
        days__date=date, 
        church=user.profile.church
    ).select_related('church').last()


def _get_fast_on_date(request):
    """Returns the fast for the user's church on a given day whether the user is participating in it or not."""
    date_str = request.query_params.get("date")
    if date_str is None:
        # get today by default
        date = datetime.date.today()
    else:
        date = _parse_date_str(date_str)

    church = request_church(request, allow_authenticated_override=True)

    # Filter the fasts based on the church
    # there should not be multiple fasts per day, but in case of bug, return last created
    return Fast.objects.filter(
        church=church, 
        days__date=date
    ).select_related('church').last()


def _parse_date_str(date_str):
    """Parses a date string in the format yyyymmdd or yyyy-mm-dd into a date object.

    Both formats are validated exactly: exactly eight ASCII digits, or exactly four
    digits, '-', two digits, '-', two digits. Non-zero-padded or otherwise malformed
    strings return None.
    """
    if isinstance(date_str, str) and len(date_str) == 8 and date_str.isdigit():
        fmt = "%Y%m%d"
    elif (
        isinstance(date_str, str)
        and len(date_str) == 10
        and date_str[4] == "-"
        and date_str[7] == "-"
        and date_str[:4].isdigit()
        and date_str[5:7].isdigit()
        and date_str[8:].isdigit()
    ):
        fmt = "%Y-%m-%d"
    else:
        logging.error(
            "Date string %s did not follow the expected formats yyyymmdd or yyyy-mm-dd. Returning None.",
            date_str,
        )
        return None
    try:
        return datetime.datetime.strptime(date_str, fmt).date()
    except ValueError:
        logging.error(
            "Date string %s did not follow the expected formats yyyymmdd or yyyy-mm-dd. Returning None.",
            date_str,
        )
        return None


class FastParticipantsMapView(views.APIView):
    """
    API view to retrieve the participants map for a specific fast.

    This view returns the URL to the most recent generated map for the fast identified by the `fast_id` in the URL.
    If no map exists or if the map is older than a day, it triggers asynchronous generation of a new map.
    
    Permissions:
        - IsAuthenticated: Only authenticated users can access this view.
    
    URL Parameters:
        - fast_id: The ID of the fast for which to retrieve the map.
        
    Query Parameters:
        - force_update: If set to 'true', forces regeneration of the map regardless of age.

    Returns:
        - Map metadata including URL, last updated timestamp, participant count, and format.
        - If no map exists yet, returns a 202 Accepted response indicating a map is being generated.
    """
    permission_classes = [permissions.IsAuthenticated]

    @method_decorator(cache_page(60 * 60))  # Cache for 1 hour
    @method_decorator(vary_on_headers('Authorization'))
    def get(self, request, fast_id):
        try:
            # Set context for Sentry errors
            sentry_sdk.set_context("request_info", {
                "fast_id": fast_id,
                "user_id": request.user.id,
                "church_id": request.user.profile.church_id if hasattr(request.user, 'profile') else None
            })
            
            # Add breadcrumb for better debugging
            sentry_sdk.add_breadcrumb(
                category="api",
                message=f"Fetching participants map for fast {fast_id}",
                level="info"
            )
            
            # Check if force_update is requested
            force_update = request.query_params.get('force_update', '').lower() == 'true'
            
            # If force_update is requested, bypass the cache
            if force_update:
                return self._get_map(request, fast_id, force_update=True)
                
            return self._get_map(request, fast_id)
        except Exception as e:
            # Capture the exception with additional context
            sentry_sdk.capture_exception(e)
            
            # Log the error for local debugging
            logging.error(f"Error retrieving participant map: {str(e)}")
            
            # Re-raise for Django's standard error handling
            raise
    
    def _get_map(self, request, fast_id, force_update=False):
        """Internal method to get or generate the map."""
        # Use a custom Sentry transaction for performance monitoring
        with sentry_sdk.start_transaction(op="api.get_map", name=f"Get Fast Map {fast_id}"):
            current_fast = Fast.objects.filter(id=fast_id).first()

            if not current_fast:
                return response.Response({"detail": "Fast not found."}, status=404)
                
            # Check if a map exists for this fast
            with sentry_sdk.start_span(op="db.query", description="Check for existing map"):
                map_obj = FastParticipantMap.objects.filter(fast=current_fast).order_by('-last_updated').first()
            
            # If no map exists, if it's older than a day, or if force_update is requested, generate a new one
            if not map_obj or (timezone.now() - map_obj.last_updated).days >= 1 or force_update:
                # Add context about map regeneration decision
                map_age = (timezone.now() - map_obj.last_updated).days if map_obj else None
                reason = (
                    "not_exists" if not map_obj
                    else "outdated" if map_age is not None and map_age >= 1
                    else "force_update"
                )
                sentry_sdk.set_context("map_generation", {
                    "reason": reason,
                    "map_age_days": map_age,
                    "force_update": force_update
                })
                
                # Trigger async task to generate the map
                with sentry_sdk.start_span(op="task.queue", description="Queue map generation task"):
                    generate_participant_map.delay(fast_id)
                
                if not map_obj:
                    # If no map exists yet, return a 202 Accepted response
                    return response.Response(
                        {"detail": "Map is being generated. Please try again in a few minutes."},
                        status=202
                    )
                elif force_update:
                    # If force_update was requested, inform the user
                    return response.Response({
                        "detail": (
                            "Map update has been triggered. The current map is "
                            "being returned, but a new one is being generated."
                        ),
                        "map": FastParticipantMapSerializer(map_obj).data
                    })
            
            # Return the map data
            serializer = FastParticipantMapSerializer(map_obj)
            return response.Response(serializer.data)


class FastIntentionView(views.APIView):
    """
    API view to manage a user's intention for a specific fast.

    GET    → returns the user's active intention for the fast, or 404.
    PUT    → upsert intention. Body: { text, is_public }.
    DELETE → clear intention text (keeps the row).

    Permissions:
        - IsAuthenticated
        - 403 if user is not a participant in the fast
    """
    permission_classes = [permissions.IsAuthenticated]

    def _get_fast(self, fast_id):
        return get_object_or_404(Fast, id=fast_id)

    def _check_membership(self, fast, user):
        if not fast.profiles.filter(user=user).exists():
            return response.Response(
                {"detail": "You are not a participant in this fast."},
                status=status.HTTP_403_FORBIDDEN
            )
        return None

    def get(self, request, fast_id):
        fast = self._get_fast(fast_id)
        membership_error = self._check_membership(fast, request.user)
        if membership_error:
            return membership_error

        intention = FastIntention.objects.filter(
            user=request.user,
            fast=fast,
            is_active=True
        ).first()

        if not intention:
            return response.Response(
                {"detail": "No active intention found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = FastIntentionSerializer(intention)
        return response.Response(serializer.data)

    def put(self, request, fast_id):
        fast = self._get_fast(fast_id)
        membership_error = self._check_membership(fast, request.user)
        if membership_error:
            return membership_error

        text = request.data.get('text', '').strip()
        is_public = request.data.get('is_public', False)

        # Validate text length
        if len(text) > 280:
            return response.Response(
                {"detail": "Intention text must be 280 characters or fewer."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check profanity
        if text and profanity.contains_profanity(text):
            return response.Response(
                {"detail": "The intention text contains inappropriate language."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Look for existing intention (any state) to determine if created or updated
        existing = FastIntention.objects.filter(
            user=request.user,
            fast=fast,
        ).first()

        if existing:
            # Update existing (could be soft-kept or active)
            existing.text = text
            existing.is_public = is_public
            existing.is_active = True
            existing.matched_tags = None  # stale; recomputed async below
            existing.save()
            intention = existing
            created = False
        else:
            # Create new
            intention = FastIntention.objects.create(
                user=request.user,
                fast=fast,
                text=text,
                is_public=is_public,
                is_active=True,
            )
            created = True

        if intention.text.strip():
            tag_intention_prayers.delay(intention.id)

        # Invalidate participant cache since visibility may have changed
        invalidate_fast_participants_cache(fast.id)

        serializer = FastIntentionSerializer(intention)
        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return response.Response(serializer.data, status=status_code)

    def delete(self, request, fast_id):
        fast = self._get_fast(fast_id)
        membership_error = self._check_membership(fast, request.user)
        if membership_error:
            return membership_error

        intention = FastIntention.objects.filter(
            user=request.user,
            fast=fast,
            is_active=True
        ).first()

        if intention:
            intention.text = ''
            intention.save()
            invalidate_fast_participants_cache(fast.id)

        return response.Response(
            {"detail": "Intention cleared."},
            status=status.HTTP_200_OK
        )


class RecommendedPrayersView(views.APIView):
    """
    GET /api/intentions/recommend-prayers/?fast=<id>

    Returns up to 5 prayers from the fast's church, matched to the user's
    active intention via a curated keyword→tag map and ranked by tag overlap
    (issue #450). If `fast` is omitted, uses the user's fast for today.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from hub.intention_recommendations import recommended_prayers
        from prayers.serializers import PrayerSerializer

        fast_id = request.query_params.get('fast')
        if fast_id:
            try:
                fast = get_object_or_404(Fast, id=int(fast_id))
            except ValueError:
                return response.Response(
                    {"detail": "Invalid fast id."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            fast = _get_user_fast_on_date(request.user, datetime.date.today())
            if fast is None:
                return response.Response(
                    {"detail": "No fast found for today."},
                    status=status.HTTP_404_NOT_FOUND
                )

        intention = FastIntention.objects.filter(
            user=request.user,
            fast=fast,
            is_active=True,
        ).first()

        if not intention or not intention.text.strip():
            return response.Response(
                {"detail": "No active intention found."},
                status=status.HTTP_404_NOT_FOUND
            )

        prayers = recommended_prayers(intention, fast)
        serializer = PrayerSerializer(prayers, many=True, context={'request': request})
        return response.Response(serializer.data)
