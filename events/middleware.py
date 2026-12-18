"""
Middleware to automatically track app open, session start/end,
and ingest UTM parameters for attribution.

This is lightweight and safe: it gracefully skips tracking if event types are
not initialized, and only runs for authenticated users.
"""

import re
import uuid
from django.db import transaction
from django.utils import timezone
from django.core.cache import cache
from django.utils.deprecation import MiddlewareMixin
from django.conf import settings
from hub.models import Profile


def sanitize_attribution(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if re.fullmatch(r'[a-z0-9][a-z0-9 ._~+-]{0,99}', value) else None


def session_cache_key(user_id):
    """Cache key for a user's current analytics session (shared with views)."""
    return f"analytics:session:{user_id}"


class AnalyticsTrackingMiddleware(MiddlewareMixin):
    """
    Tracks per-request analytics for authenticated users:
    - Starts a new session when inactivity exceeds configured threshold
    - Emits app_open and session_start when a session starts
    - Emits session_end for the previous session when a new session starts after inactivity
    - Ingests UTM parameters and stores them on the user's profile
    """

    def process_request(self, request):
        from bahk.public_api.traffic import is_public_request

        if is_public_request(request):
            return None
        # For API requests, try to authenticate using JWT first
        user = self._get_authenticated_user(request)
        if not user or not user.is_authenticated:
            return None

        # Admin list filters reuse attribution parameter names.
        if not request.path_info.startswith('/admin/'):
            self._ingest_utm_params(request, user)

        # Session management
        now = timezone.now()
        timeout_minutes = getattr(settings, 'ANALYTICS_SESSION_TIMEOUT_MINUTES', 30)
        inactivity_seconds = timeout_minutes * 60

        sess_key = session_cache_key(user.id)
        last_seen_key = f"analytics:last_seen:{user.id}"

        session_data = cache.get(sess_key)
        last_seen = cache.get(last_seen_key)

        should_start_new_session = (
            session_data is None or last_seen is None or (now - last_seen).total_seconds() > inactivity_seconds
        )

        # If we're starting a new session and we have an old one, end it first
        if should_start_new_session and session_data and last_seen:
            try:
                from .models import Event, EventType
                duration_seconds = max(0, int((last_seen - session_data.get('start')).total_seconds())) if session_data.get('start') else 0
                Event.create_event(
                    event_type_code=EventType.SESSION_END,
                    user=user,
                    title='Session ended',
                    data={
                        'session_id': session_data.get('id'),
                        'duration_seconds': duration_seconds,
                        'requests': session_data.get('requests', 0),
                    },
                    request=request,
                )
            except Exception:
                # Skip on any error, including missing event types
                pass

        if should_start_new_session:
            # Start a fresh session
            new_session = {
                'id': str(uuid.uuid4()),
                'start': now,
                'requests': 0,
            }
            cache.set(sess_key, new_session, timeout=inactivity_seconds * 4)

            # Emit app_open and session_start
            try:
                from .models import Event, EventType
                base_data = {
                    'session_id': new_session['id'],
                    'path': request.path,
                    'app_version': request.META.get('HTTP_X_APP_VERSION'),
                    'platform': request.META.get('HTTP_X_PLATFORM'),
                }
                Event.create_event(
                    event_type_code=EventType.APP_OPEN,
                    user=user,
                    title='App opened',
                    data=base_data,
                    request=request,
                )
                Event.create_event(
                    event_type_code=EventType.SESSION_START,
                    user=user,
                    title='Session started',
                    data=base_data,
                    request=request,
                )
            except Exception:
                pass

            session_data = new_session

        # Update counters and last seen
        if session_data:
            session_data['requests'] = session_data.get('requests', 0) + 1
            cache.set(sess_key, session_data, timeout=inactivity_seconds * 4)

        cache.set(last_seen_key, now, timeout=inactivity_seconds * 4)

        return None

    def _get_authenticated_user(self, request):
        """
        Get authenticated user, handling both session and JWT authentication.
        """
        # First try the standard Django user (for admin/session auth)
        user = getattr(request, 'user', None)
        if user and user.is_authenticated:
            return user
        
        # For API requests with JWT tokens, manually authenticate
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if auth_header.startswith('Bearer '):
            # Extract token more robustly, handling multiple spaces and missing tokens
            token_parts = auth_header.split(' ', 1)
            if len(token_parts) < 2:
                return None
            token = token_parts[1].strip()
            if not token:
                return None
            try:
                from rest_framework_simplejwt.authentication import JWTAuthentication
                from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
                
                jwt_authenticator = JWTAuthentication()
                validated_token = jwt_authenticator.get_validated_token(token)
                user = jwt_authenticator.get_user(validated_token)
                
                if user and user.is_authenticated:
                    # Set the user on the request for consistency
                    request.user = user
                    return user
                    
            except (InvalidToken, TokenError, Exception):
                # Token is invalid or expired, skip tracking
                pass

        return None

    def _ingest_utm_params(self, request, user):
        params = getattr(request, 'query_params', None) or getattr(request, 'GET', {})
        utm_source = sanitize_attribution(params.get('utm_source'))
        join_source = sanitize_attribution(params.get('join_source')) or sanitize_attribution(
            request.META.get('HTTP_X_JOIN_SOURCE')
        )
        if not utm_source and not join_source:
            return

        try:
            # Serialize competing first touches and avoid a stale user.profile cache.
            with transaction.atomic():
                profile = Profile.objects.select_for_update().get(user=user)
                updates = {}
                if utm_source and not profile.utm_source:
                    updates['utm_source'] = utm_source
                    campaign = sanitize_attribution(params.get('utm_campaign'))
                    if campaign and not profile.utm_campaign:
                        updates['utm_campaign'] = campaign
                if join_source and not profile.join_source:
                    updates['join_source'] = join_source

                if updates:
                    Profile.objects.filter(pk=profile.pk).update(**updates)
                    for field, value in updates.items():
                        setattr(profile, field, value)
            user.profile = profile
        except Exception:
            # Missing profiles and attribution failures must not interrupt the request.
            pass
