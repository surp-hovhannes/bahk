"""
Tests for AnalyticsTrackingMiddleware.

This module tests the analytics tracking middleware that handles:
- Session management and tracking
- App open/session start/end events
- No screen views inferred from GET requests
- UTM parameter ingestion
- Attribution tracking
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, RequestFactory, override_settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from events.middleware import AnalyticsTrackingMiddleware, sanitize_attribution
from events.models import Event, EventType
from hub.models import Profile, Church

User = get_user_model()


class AttributionSanitizerTests(SimpleTestCase):
    def test_normalizes_allowed_values(self):
        self.assertEqual(sanitize_attribution('  2 Lent._~+-  '), '2 lent._~+-')
        self.assertEqual(sanitize_attribution('A' * 100), 'a' * 100)

    def test_rejects_invalid_values(self):
        for value in (None, '', '   ', 'a@b.com', 'a' * 101, 'a/b', 'a:b', 'a%b',
                      'a"b', "a'b", 'a\nb', 'a\x00b', '_start', 'café'):
            with self.subTest(value=value):
                self.assertIsNone(sanitize_attribution(value))


@override_settings(
    ANALYTICS_SESSION_TIMEOUT_MINUTES=30,
    CACHES={
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        }
    }
)
class AnalyticsTrackingMiddlewareTest(TestCase):
    """Test AnalyticsTrackingMiddleware functionality."""
    
    def setUp(self):
        """Set up test data."""
        # Clear cache before each test
        cache.clear()
        
        # Initialize event types
        EventType.get_or_create_default_types()
        
        # Create test user and profile
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        
        self.church = Church.objects.create(name='Test Church')
        self.profile = Profile.objects.create(
            user=self.user,
            church=self.church
        )
        
        # Create middleware instance
        self.middleware = AnalyticsTrackingMiddleware(get_response=lambda r: None)
        
        # Create request factory
        self.factory = RequestFactory()
    
    def tearDown(self):
        """Clean up after each test."""
        cache.clear()
    
    def test_middleware_skips_unauthenticated_users(self):
        """Test that middleware skips processing for unauthenticated users."""
        request = self.factory.get('/')
        request.user = None
        
        initial_event_count = Event.objects.count()
        
        result = self.middleware.process_request(request)
        
        self.assertIsNone(result)
        self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_first_request_creates_session_and_events(self):
        """Test that first request creates session and emits APP_OPEN/SESSION_START events."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        request.META['HTTP_X_APP_VERSION'] = '1.2.0'
        request.META['HTTP_X_PLATFORM'] = 'ios'
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should create APP_OPEN and SESSION_START only.
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
        
        # Check APP_OPEN event
        app_open_event = Event.objects.filter(
            event_type__code=EventType.APP_OPEN,
            user=self.user
        ).first()
        
        self.assertIsNotNone(app_open_event)
        self.assertEqual(app_open_event.title, 'App opened')
        self.assertEqual(app_open_event.data['path'], '/api/fasts/')
        self.assertEqual(app_open_event.data['app_version'], '1.2.0')
        self.assertEqual(app_open_event.data['platform'], 'ios')
        self.assertIn('session_id', app_open_event.data)
        
        # Check SESSION_START event
        session_start_event = Event.objects.filter(
            event_type__code=EventType.SESSION_START,
            user=self.user
        ).first()
        
        self.assertIsNotNone(session_start_event)
        self.assertEqual(session_start_event.title, 'Session started')
        self.assertEqual(session_start_event.data['session_id'], app_open_event.data['session_id'])
    
    def test_get_requests_never_create_screen_views(self):
        """GET requests never imply a UI screen view, regardless of screen or API hints."""
        for path, extra in (
            ('/api/profile/', {}),
            ('/api/fasts/', {'HTTP_X_SCREEN': 'fasts_list'}),
            ('/api/profile/?screen=profile_edit', {}),
            ('/home/', {}),
            ('/webhooks/', {'HTTP_X_API_REQUEST': 'true'}),
        ):
            with self.subTest(path=path, extra=extra):
                cache.clear()
                Event.objects.all().delete()
                request = self.factory.get(path, **extra)
                request.user = self.user
                self.middleware.process_request(request)
                self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
                self.assertEqual(Event.objects.filter(event_type__code=EventType.APP_OPEN).count(), 1)
                self.assertEqual(Event.objects.filter(event_type__code=EventType.SESSION_START).count(), 1)

    def test_post_requests_do_not_create_screen_views(self):
        """Test that POST requests do not create SCREEN_VIEW events."""
        request = self.factory.post('/api/fasts/')
        request.user = self.user
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should create APP_OPEN and SESSION_START, but not SCREEN_VIEW
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
        
        screen_view_events = Event.objects.filter(
            event_type__code=EventType.SCREEN_VIEW,
            user=self.user
        )
        
        self.assertEqual(screen_view_events.count(), 0)

    def test_session_continuation_within_timeout(self):
        """Test that requests within session timeout continue existing session."""
        # First request creates session
        request1 = self.factory.get('/api/fasts/')
        request1.user = self.user
        
        self.middleware.process_request(request1)
        
        initial_event_count = Event.objects.count()
        
        # Second request within timeout (should not create new session)
        request2 = self.factory.get('/api/profile/')
        request2.user = self.user
        
        self.middleware.process_request(request2)
        
        # Continuing a session updates counters without emitting events.
        self.assertEqual(Event.objects.count(), initial_event_count)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
        self.assertEqual(cache.get(f'analytics:session:{self.user.id}')['requests'], 2)

    def test_session_timeout_creates_new_session(self):
        """Test that requests after session timeout create new session."""
        # First request creates session
        request1 = self.factory.get('/api/fasts/')
        request1.user = self.user
        
        self.middleware.process_request(request1)
        
        # Get the session ID from first session
        first_session_event = Event.objects.filter(
            event_type__code=EventType.SESSION_START,
            user=self.user
        ).first()
        first_session_id = first_session_event.data['session_id']
        
        # Simulate session timeout by manipulating cache
        sess_key = f"analytics:session:{self.user.id}"
        last_seen_key = f"analytics:last_seen:{self.user.id}"
        
        # Set last seen time to 31 minutes ago (past timeout)
        past_time = timezone.now() - timedelta(minutes=31)
        cache.set(last_seen_key, past_time, timeout=3600)
        
        initial_event_count = Event.objects.count()
        
        # Second request after timeout
        request2 = self.factory.get('/api/profile/')
        request2.user = self.user
        
        self.middleware.process_request(request2)
        
        # Should create SESSION_END, APP_OPEN and SESSION_START.
        self.assertEqual(Event.objects.count(), initial_event_count + 3)
        
        # Check SESSION_END event was created
        session_end_event = Event.objects.filter(
            event_type__code=EventType.SESSION_END,
            user=self.user
        ).first()
        
        self.assertIsNotNone(session_end_event)
        self.assertEqual(session_end_event.title, 'Session ended')
        self.assertEqual(session_end_event.data['session_id'], first_session_id)
        self.assertIn('duration_seconds', session_end_event.data)
        self.assertIn('requests', session_end_event.data)
        
        # Check new session was created
        new_session_events = Event.objects.filter(
            event_type__code=EventType.SESSION_START,
            user=self.user
        ).order_by('-timestamp')
        
        self.assertEqual(new_session_events.count(), 2)  # Old and new session
        
        new_session_event = new_session_events.first()
        new_session_id = new_session_event.data['session_id']
        
        # Session IDs should be different
        self.assertNotEqual(first_session_id, new_session_id)
    
    def test_utm_parameter_ingestion_via_query_params(self):
        """Test UTM parameter ingestion via query parameters."""
        request = self.factory.get('/api/fasts/?utm_source=facebook&utm_campaign=lent2024')
        request.user = self.user
        
        # Clear existing UTM data
        self.profile.utm_source = None
        self.profile.utm_campaign = None
        self.profile.save()
        
        self.middleware.process_request(request)
        
        # Reload profile from database
        self.profile.refresh_from_db()
        
        self.assertEqual(self.profile.utm_source, 'facebook')
        self.assertEqual(self.profile.utm_campaign, 'lent2024')
    
    def test_utm_parameter_ingestion_via_drf_query_params(self):
        """Test UTM parameter ingestion via DRF request.query_params."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        
        # Simulate DRF request with query_params
        request.query_params = {
            'utm_source': 'instagram',
            'utm_campaign': 'easter2024'
        }
        
        # Clear existing UTM data
        self.profile.utm_source = None
        self.profile.utm_campaign = None
        self.profile.save()
        
        self.middleware.process_request(request)
        
        # Reload profile from database
        self.profile.refresh_from_db()
        
        self.assertEqual(self.profile.utm_source, 'instagram')
        self.assertEqual(self.profile.utm_campaign, 'easter2024')
    
    def test_join_source_parameter_ingestion(self):
        """Test join_source parameter ingestion."""
        request = self.factory.get('/api/fasts/?join_source=push_notification')
        request.user = self.user
        
        # Clear existing join_source data
        self.profile.join_source = None
        self.profile.save()
        
        self.middleware.process_request(request)
        
        # Reload profile from database
        self.profile.refresh_from_db()
        
        self.assertEqual(self.profile.join_source, 'push_notification')
    
    def test_join_source_via_header(self):
        """Test join_source parameter ingestion via header."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        request.META['HTTP_X_JOIN_SOURCE'] = 'email_link'
        
        # Clear existing join_source data
        self.profile.join_source = None
        self.profile.save()
        
        self.middleware.process_request(request)
        
        # Reload profile from database
        self.profile.refresh_from_db()
        
        self.assertEqual(self.profile.join_source, 'email_link')
    
    def ingest(self, path='/api/fasts/', header=None, **params):
        request = self.factory.get(path, params, HTTP_X_JOIN_SOURCE=header)
        request.user = self.user
        self.middleware.process_request(request)
        self.profile.refresh_from_db()

    def test_existing_attribution_wins_even_with_stale_profile_cache(self):
        Profile.objects.filter(pk=self.profile.pk).update(
            utm_source='facebook', utm_campaign='lent2024', join_source='email'
        )
        self.ingest(utm_source='instagram', utm_campaign='easter2024', header='push')
        self.assertEqual(self.profile.utm_source, 'facebook')
        self.assertEqual(self.profile.utm_campaign, 'lent2024')
        self.assertEqual(self.profile.join_source, 'email')

    def test_normalizes_and_keeps_first_join_source_independently(self):
        self.ingest(header='  Email_Link  ')
        self.ingest(utm_source='  Web  ', utm_campaign=' Lent 2026 ', join_source='push')
        self.assertEqual(self.profile.utm_source, 'web')
        self.assertEqual(self.profile.utm_campaign, 'lent 2026')
        self.assertEqual(self.profile.join_source, 'email_link')

    def test_invalid_sources_and_unpaired_campaign_are_ignored(self):
        self.ingest(utm_campaign='lent', header='a@b.com')
        for value in ('a@b.com', 'a' * 101, 'a/b', '', '   '):
            with self.subTest(value=value):
                self.ingest(utm_source=value, utm_campaign='lent', join_source=value)
                self.assertIsNone(self.profile.utm_source)
                self.assertIsNone(self.profile.utm_campaign)
                self.assertIsNone(self.profile.join_source)

    def test_invalid_campaign_cannot_be_filled_by_later_touch(self):
        self.ingest(utm_source='web', utm_campaign='bad/path')
        self.ingest(utm_source='web', utm_campaign='later', join_source='push')
        self.assertEqual(self.profile.utm_source, 'web')
        self.assertIsNone(self.profile.utm_campaign)
        self.assertEqual(self.profile.join_source, 'push')

    def test_preserves_legacy_campaign_with_blank_source(self):
        Profile.objects.filter(pk=self.profile.pk).update(utm_source='', utm_campaign='legacy', join_source='')
        self.ingest(utm_source='web', utm_campaign='later', join_source='push')
        self.assertEqual(self.profile.utm_source, 'web')
        self.assertEqual(self.profile.utm_campaign, 'legacy')
        self.assertEqual(self.profile.join_source, 'push')

    def test_public_request_skips_attribution(self):
        self.ingest('/api/v1/fasts/', utm_source='web', utm_campaign='lent', header='email')
        self.assertIsNone(self.profile.utm_source)
        self.assertIsNone(self.profile.utm_campaign)
        self.assertIsNone(self.profile.join_source)

    def test_user_without_profile_skips_utm_ingestion(self):
        """Test that UTM ingestion is skipped for users without profiles."""
        # Create user without profile
        user_no_profile = User.objects.create_user(
            username='noprofile',
            email='noprofile@example.com'
        )
        
        request = self.factory.get('/api/fasts/?utm_source=facebook')
        request.user = user_no_profile
        
        initial_event_count = Event.objects.count()
        
        # Should not raise an error
        result = self.middleware.process_request(request)
        
        self.assertIsNone(result)
        # Session events should still be created.
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
    
    def test_graceful_error_handling_in_event_creation(self):
        """Test that errors in event creation don't break the middleware."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        
        # Mock Event.create_event to raise an exception
        with patch('events.models.Event.create_event', side_effect=Exception('DB Error')):
            # Should not raise an exception
            result = self.middleware.process_request(request)
            
            self.assertIsNone(result)
    
    def test_graceful_error_handling_in_utm_ingestion(self):
        """Test that errors in UTM ingestion don't break the middleware."""
        request = self.factory.get('/api/fasts/?utm_source=facebook')
        request.user = self.user
        
        with patch('django.db.models.query.QuerySet.update', side_effect=Exception('Write error')) as update:
            # Should not raise an exception
            result = self.middleware.process_request(request)
            
            update.assert_called_once_with(utm_source='facebook')
            self.assertIsNone(result)
    
    def test_session_request_counter_increments(self):
        """Test that session request counter increments correctly."""
        # First request
        request1 = self.factory.get('/api/fasts/')
        request1.user = self.user
        self.middleware.process_request(request1)
        
        # Second request (same session)
        request2 = self.factory.get('/api/profile/')
        request2.user = self.user
        self.middleware.process_request(request2)
        
        # Check session data in cache
        sess_key = f"analytics:session:{self.user.id}"
        session_data = cache.get(sess_key)
        
        self.assertIsNotNone(session_data)
        self.assertEqual(session_data['requests'], 2)
    
    @override_settings(ANALYTICS_SESSION_TIMEOUT_MINUTES=60)
    def test_custom_session_timeout_setting(self):
        """Test that custom session timeout setting is respected."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        
        self.middleware.process_request(request)
        
        # Check that cache timeout is set to 4x the session timeout (60 * 60 * 4 = 14400)
        sess_key = f"analytics:session:{self.user.id}"
        
        # We can't directly check the TTL, but we can verify the session was created
        session_data = cache.get(sess_key)
        self.assertIsNotNone(session_data)
    
    def test_session_id_is_valid_uuid(self):
        """Test that generated session IDs are valid UUIDs."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user
        
        self.middleware.process_request(request)
        
        session_start_event = Event.objects.filter(
            event_type__code=EventType.SESSION_START,
            user=self.user
        ).first()
        
        session_id = session_start_event.data['session_id']
        
        # Should be able to parse as UUID without raising exception
        parsed_uuid = uuid.UUID(session_id)
        self.assertEqual(str(parsed_uuid), session_id)
    
    def test_jwt_authentication_valid_token(self):
        """Test that valid JWT tokens are properly authenticated."""
        from rest_framework_simplejwt.tokens import RefreshToken
        
        # Generate a valid JWT token
        refresh = RefreshToken.for_user(self.user)
        access_token = str(refresh.access_token)
        
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = f'Bearer {access_token}'
        # Don't set request.user to simulate API request
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should authenticate user and create events
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
        
        # Verify user was set on request
        self.assertEqual(request.user, self.user)
    
    def test_jwt_authentication_multiple_spaces_after_bearer(self):
        """Test that JWT parsing handles multiple spaces after 'Bearer'."""
        from rest_framework_simplejwt.tokens import RefreshToken
        
        refresh = RefreshToken.for_user(self.user)
        access_token = str(refresh.access_token)
        
        request = self.factory.get('/api/fasts/')
        # Multiple spaces after Bearer
        request.META['HTTP_AUTHORIZATION'] = f'Bearer    {access_token}'
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should still authenticate and create events
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
        self.assertEqual(request.user, self.user)
    
    def test_jwt_authentication_no_token_after_bearer(self):
        """Test that JWT parsing handles 'Bearer ' with no token."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Bearer '
        
        initial_event_count = Event.objects.count()
        
        result = self.middleware.process_request(request)
        
        # Should skip tracking (no authentication)
        self.assertIsNone(result)
        self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_jwt_authentication_only_bearer_no_space(self):
        """Test that JWT parsing handles 'Bearer' with no space or token."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Bearer'
        
        initial_event_count = Event.objects.count()
        
        result = self.middleware.process_request(request)
        
        # Should skip tracking (no authentication)
        self.assertIsNone(result)
        self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_jwt_authentication_empty_token(self):
        """Test that JWT parsing handles empty token after Bearer."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Bearer   '  # Only spaces after Bearer
        
        initial_event_count = Event.objects.count()
        
        result = self.middleware.process_request(request)
        
        # Should skip tracking (no valid token)
        self.assertIsNone(result)
        self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_jwt_authentication_invalid_token(self):
        """Test that invalid JWT tokens are handled gracefully."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Bearer invalid_token_here'
        
        initial_event_count = Event.objects.count()
        
        result = self.middleware.process_request(request)
        
        # Should skip tracking (invalid token)
        self.assertIsNone(result)
        self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_jwt_authentication_expired_token(self):
        """Test that expired JWT tokens are handled gracefully."""
        from rest_framework_simplejwt.tokens import RefreshToken
        from unittest.mock import patch
        from rest_framework_simplejwt.exceptions import TokenError
        
        refresh = RefreshToken.for_user(self.user)
        access_token = str(refresh.access_token)
        
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = f'Bearer {access_token}'
        
        # Mock token validation to raise TokenError (simulating expired token)
        with patch('rest_framework_simplejwt.authentication.JWTAuthentication.get_validated_token', 
                   side_effect=TokenError('Token is expired')):
            initial_event_count = Event.objects.count()
            
            result = self.middleware.process_request(request)
            
            # Should skip tracking (expired token)
            self.assertIsNone(result)
            self.assertEqual(Event.objects.count(), initial_event_count)
    
    def test_jwt_authentication_fallback_to_session_auth(self):
        """Test that middleware falls back to session authentication when JWT fails."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Bearer invalid_token'
        request.user = self.user  # Session authenticated user
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should use session auth and create events
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
    
    def test_jwt_authentication_no_authorization_header(self):
        """Test that requests without Authorization header fall back to session auth."""
        request = self.factory.get('/api/fasts/')
        request.user = self.user  # Session authenticated user
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should use session auth and create events
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())
    
    def test_jwt_authentication_non_bearer_token(self):
        """Test that non-Bearer authorization headers are ignored."""
        request = self.factory.get('/api/fasts/')
        request.META['HTTP_AUTHORIZATION'] = 'Basic dXNlcjpwYXNz'  # Basic auth
        request.user = self.user  # Session authenticated user
        
        initial_event_count = Event.objects.count()
        
        self.middleware.process_request(request)
        
        # Should use session auth and create events
        self.assertEqual(Event.objects.count(), initial_event_count + 2)
        self.assertFalse(Event.objects.filter(event_type__code=EventType.SCREEN_VIEW).exists())