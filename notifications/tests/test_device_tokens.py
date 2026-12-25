from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APITestCase, APIClient
from rest_framework import status
from unittest.mock import patch
from exponent_server_sdk import PushTicket
from ..models import DeviceToken
from ..tasks import send_push_notification_task, send_push_notification_to_users_task
from ..views import _device_token_log_id
from ..utils import send_push_notification
from tests.fixtures.test_data import TestDataFactory

class DeviceTokenTests(APITestCase):
    def unregister(self, token):
        return self.client.post('/api/notifications/unregister-device-token/', {'token': token}, format='json')

    def test_unregister_requires_authentication_and_a_string(self):
        for body in ({}, {'token': None}, {'token': 123}, {'token': []}, {'token': ' '}, {'token': 'a\x00b'}, ['token']):
            with self.subTest(body=body):
                response = self.client.post('/api/notifications/unregister-device-token/', body, format='json')
                self.assertEqual(response.status_code, 400)
        self.client.force_authenticate(user=None)
        self.assertEqual(self.unregister(self.valid_token_data['token']).status_code, 401)

    def test_unregister_is_idempotent_and_registration_reactivates_same_row(self):
        device = DeviceToken.objects.create(user=self.user, **self.valid_token_data)
        with self.assertLogs('notifications.views', level='INFO') as logs:
            for token in (device.token, device.token, 'ExponentPushToken[unknown]'):
                response = self.unregister(token)
                self.assertEqual((response.status_code, response.content), (204, b''))
                device.refresh_from_db()
                self.assertFalse(device.is_active)
        self.assertNotIn(device.token, str(logs.output))
        self.assertIn(_device_token_log_id(device.token), str(logs.output))
        response = self.client.post('/api/notifications/register-device-token/', self.valid_token_data, format='json')
        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertTrue(device.is_active)

    def test_padded_token_matches_registration_and_log_id(self):
        token = self.valid_token_data['token']
        padded = f'  {token}\n'
        data = dict(self.valid_token_data, token=padded)
        url = '/api/notifications/register-device-token/'
        self.assertEqual(self.client.post(url, data, format='json').status_code, 201)
        device = DeviceToken.objects.get(token=token)
        with self.assertLogs('notifications.views', level='INFO') as logs:
            self.assertEqual(self.unregister(padded).status_code, 204)
        device.refresh_from_db()
        self.assertFalse(device.is_active)
        self.assertIn(_device_token_log_id(token), str(logs.output))
        self.assertNotIn(token, str(logs.output))
        self.assertEqual(self.client.post(url, data, format='json').status_code, 200)
        device.refresh_from_db()
        self.assertTrue(device.is_active)

    def test_previous_owner_cannot_unregister_after_account_switch(self):
        device = DeviceToken.objects.create(user=self.user, **self.valid_token_data)
        self.client.force_authenticate(user=self.user2)
        response = self.client.post('/api/notifications/register-device-token/', self.valid_token_data, format='json')
        self.assertEqual(response.status_code, 200)
        self.client.force_authenticate(user=self.user)
        response = self.unregister(device.token)
        self.assertEqual((response.status_code, response.content), (204, b''))
        device.refresh_from_db()
        self.assertTrue(device.is_active)
        self.assertEqual(device.user, self.user2)

    @patch('notifications.utils.PushClient')
    def test_queued_sends_resolve_active_devices_after_logout(self, client):
        device = DeviceToken.objects.create(user=self.user, **self.valid_token_data)
        queued = [
            send_push_notification_task.s('body', notification_type='manual', user_ids=[self.user.pk]),
            send_push_notification_to_users_task.s('body', device_token_ids=[device.pk]),
        ]
        self.assertEqual(self.unregister(device.token).status_code, 204)
        for task in queued:
            task()
        client.return_value.publish.assert_not_called()

    @patch('notifications.utils.PushClient')
    def test_in_flight_rejection_does_not_disable_new_owner(self, client):
        device = DeviceToken.objects.create(user=self.user, **self.valid_token_data)

        def switch_accounts(message):
            DeviceToken.objects.filter(pk=device.pk).update(user=self.user2)
            return {'status': 'error', 'details': {'error': 'DeviceNotRegistered'}}

        client.return_value.publish.side_effect = switch_accounts
        send_push_notification('body', notification_type='manual', users=[self.user.pk])
        client.return_value.publish.assert_called_once()
        device.refresh_from_db()
        self.assertEqual(device.user, self.user2)
        self.assertTrue(device.is_active)

    def setUp(self):
        # Create test users using TestDataFactory
        self.user = TestDataFactory.create_user(
            username='testuser@example.com',
            email='testuser@example.com',
            password='testpass123'
        )
        
        # Create a second test user for multi-user tests
        self.user2 = TestDataFactory.create_user(
            username='testuser2@example.com',
            email='testuser2@example.com',
            password='testpass123'
        )
        
        # Authenticate the client
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        
        # Sample valid token data
        self.valid_token_data = {
            'token': 'ExponentPushToken[test-device-token-123]',
            'device_type': 'ios'
        }

    def test_create_token(self):
        """Test creating a new device token"""
        url = reverse('notifications:register-device-token')
        response = self.client.post(url, self.valid_token_data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(DeviceToken.objects.count(), 1)
        self.assertEqual(DeviceToken.objects.get().token, self.valid_token_data['token'])
        self.assertEqual(DeviceToken.objects.get().user, self.user)

    def test_update_existing_token(self):
        """Test updating an existing device token"""
        # Create initial token
        url = reverse('notifications:register-device-token')
        response1 = self.client.post(url, self.valid_token_data, format='json')
        
        # Update token
        new_token_data = {
            'token': 'ExponentPushToken[new-device-token-456]',
            'device_type': 'android'
        }
        response2 = self.client.post(url, new_token_data, format='json')
        
        # Check that both tokens exist for the user
        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(DeviceToken.objects.count(), 2)
        tokens = DeviceToken.objects.filter(user=self.user)
        self.assertEqual(tokens.count(), 2)
        self.assertTrue(tokens.filter(token=self.valid_token_data['token']).exists())
        self.assertTrue(tokens.filter(token=new_token_data['token']).exists())

    @override_settings(NOTIFICATION_TELEMETRY_ENABLED=False)
    def assert_reregistration_reactivates_token(self, registering_user):
        token = DeviceToken.objects.create(user=self.user, is_active=False, **self.valid_token_data)
        self.client.force_authenticate(user=registering_user)

        response = self.client.post(
            reverse('notifications:register-device-token'), self.valid_token_data, format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        token.refresh_from_db()
        self.assertTrue(token.is_active)
        self.assertTrue(response.data['is_active'])
        self.assertEqual(token.user, registering_user)
        self.assertEqual(DeviceToken.objects.count(), 1)

        with patch('notifications.utils.PushClient') as push_client:
            publish = push_client.return_value.publish
            publish.return_value = PushTicket(
                push_message=None, status='ok', message=None, details=None, id='test-ticket',
            )
            result = send_push_notification('Test notification', notification_type='manual', users=[registering_user])

        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[0].to, token.token)
        self.assertEqual(result['sent'], 1)
        self.assertTrue(result['success'])

    def test_inactive_token_reregistered_by_same_user(self):
        self.assert_reregistration_reactivates_token(self.user)

    def test_inactive_token_reregistered_by_different_user(self):
        self.assert_reregistration_reactivates_token(self.user2)

    def test_client_cannot_deactivate_token(self):
        url = reverse('notifications:register-device-token')
        data = {**self.valid_token_data, 'is_active': False}
        for expected_status in (status.HTTP_201_CREATED, status.HTTP_200_OK):
            with self.subTest(expected_status=expected_status):
                response = self.client.post(url, data, format='json')

                self.assertEqual(response.status_code, expected_status, response.data)
                self.assertTrue(response.data['is_active'])
                self.assertTrue(DeviceToken.objects.get(token=data['token']).is_active)

    def test_create_token_invalid_data(self):
        """Test creating a token with invalid data"""
        url = reverse('notifications:register-device-token')
        invalid_data = {
            'token': '',  # Empty token
            'device_type': 'ios'
        }
        response = self.client.post(url, invalid_data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(DeviceToken.objects.count(), 0)

    def test_create_token_invalid_device_type(self):
        """Test creating a token with invalid device type"""
        url = reverse('notifications:register-device-token')
        invalid_data = {
            'token': 'ExponentPushToken[test-token]',
            'device_type': 'invalid_type'
        }
        response = self.client.post(url, invalid_data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(DeviceToken.objects.count(), 0)

    def test_user_with_multiple_device_tokens(self):
        """Test a user having multiple device tokens"""
        url = reverse('notifications:register-device-token')
        
        # Create first token
        token1_data = {
            'token': 'ExponentPushToken[token1]',
            'device_type': 'ios'
        }
        response1 = self.client.post(url, token1_data, format='json')
        
        # Create second token
        token2_data = {
            'token': 'ExponentPushToken[token2]',
            'device_type': 'android'
        }
        response2 = self.client.post(url, token2_data, format='json')
        
        # Verify both tokens exist
        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(DeviceToken.objects.count(), 2)
        tokens = DeviceToken.objects.filter(user=self.user)
        self.assertEqual(tokens.count(), 2)
        self.assertTrue(tokens.filter(token='ExponentPushToken[token1]').exists())
        self.assertTrue(tokens.filter(token='ExponentPushToken[token2]').exists())

    def test_multiple_users_same_device_token(self):
        """Test multiple users using the same device token"""
        url = reverse('notifications:register-device-token')
        
        # Create token for first user
        response1 = self.client.post(url, self.valid_token_data, format='json')
        
        # Switch to second user
        self.client.force_authenticate(user=self.user2)
        
        # Try to use same token for second user
        response2 = self.client.post(url, self.valid_token_data, format='json')
        
        # Verify token ownership changed
        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        self.assertEqual(DeviceToken.objects.count(), 1)
        token = DeviceToken.objects.get()
        self.assertEqual(token.user, self.user2)
        self.assertEqual(token.token, self.valid_token_data['token'])

    @patch('notifications.views.logger')
    def test_token_ownership_change_logging(self, mock_logger):
        """Test that token ownership changes are logged"""
        url = reverse('notifications:register-device-token')
        
        # Create initial token
        response1 = self.client.post(url, self.valid_token_data, format='json')
        
        # Switch to second user
        self.client.force_authenticate(user=self.user2)
        
        # Try to use same token
        response2 = self.client.post(url, self.valid_token_data, format='json')
        
        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response2.status_code, status.HTTP_200_OK)

        # Verify logging without exposing the raw push token
        mock_logger.info.assert_any_call(
            'Device token ownership changed',
            extra={
                'device_token_id': _device_token_log_id(self.valid_token_data['token']),
                'old_user_id': self.user.id,
                'new_user_id': self.user2.id
            }
        )
        for call in mock_logger.info.call_args_list:
            self.assertNotIn(self.valid_token_data['token'], str(call))

@override_settings(NOTIFICATION_TELEMETRY_ENABLED=False)
class TestPushNotificationTests(APITestCase):
    def setUp(self):
        # Create a test user using TestDataFactory
        self.user = TestDataFactory.create_user(
            username='testuser@example.com',
            email='testuser@example.com',
            password='testpass123'
        )
        
        # Create a device token for the user
        self.device_token = DeviceToken.objects.create(
            user=self.user,
            token='ExponentPushToken[test-device-token]',
            device_type='ios'
        )
        
        # Authenticate the client
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        
        # Sample notification data
        self.notification_data = {
            'message': 'Test notification message',
            'title': 'Test Title'
        }

    @patch('notifications.views.send_push_notification_task')
    def test_push_notification_success(self, mock_send_push):
        """Test successful push notification"""
        url = reverse('notifications:test-push-notification')
        response = self.client.post(url, self.notification_data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_push.delay.assert_called_once_with(
            message='Test notification', notification_type='manual',
            user_ids=[self.user.id],
        )

    @override_settings(NOTIFICATION_TELEMETRY_ENABLED=True)
    @patch('notifications.views.send_push_notification_task')
    def test_push_notification_telemetry_enabled(self, mock_send_push):
        response = self.client.post(reverse('notifications:test-push-notification'), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_push.delay.assert_called_once_with(
            message='Test notification', notification_type='manual', user_ids=[self.user.id], kind='test',
        )

    @patch('notifications.views.send_push_notification_task')
    def test_push_notification_no_token(self, mock_send_push):
        """Test push notification when user has no device token"""
        # Delete the device token
        self.device_token.delete()
        
        url = reverse('notifications:test-push-notification')
        response = self.client.post(url, self.notification_data, format='json')
        
        # The view doesn't check for device token existence, so it will still return 200
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_push.delay.assert_called_once_with(
            message='Test notification', notification_type='manual',
            user_ids=[self.user.id],
        )

    @patch('notifications.views.send_push_notification_task')
    def test_push_notification_default_message(self, mock_send_push):
        """Test push notification with default message"""
        url = reverse('notifications:test-push-notification')
        response = self.client.post(url, {}, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_push.delay.assert_called_once_with(
            message='Test notification', notification_type='manual',
            user_ids=[self.user.id],
        )

    @patch('notifications.views.send_push_notification_task')
    def test_push_notification_rejects_anonymous_user(self, mock_send_push):
        """Test anonymous users cannot trigger push notification tasks"""
        unauthenticated_client = APIClient()
        url = reverse('notifications:test-push-notification')
        response = unauthenticated_client.post(url, self.notification_data, format='json')

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )
        mock_send_push.delay.assert_not_called()


class DeviceTokenAdminPushTests(TestCase):
    def setUp(self):
        self.admin_user = TestDataFactory.create_user(
            username='admin@example.com',
            email='admin@example.com',
            password='testpass123'
        )
        self.admin_user.is_staff = True
        self.admin_user.is_superuser = True
        self.admin_user.save()

        self.user = TestDataFactory.create_user(
            username='pushuser@example.com',
            email='pushuser@example.com',
            password='testpass123'
        )
        self.selected_token = DeviceToken.objects.create(
            user=self.user,
            token='ExponentPushToken[selected-token]',
            device_type='ios'
        )
        self.other_token = DeviceToken.objects.create(
            user=self.user,
            token='ExponentPushToken[other-token]',
            device_type='android'
        )

        self.client = Client()
        self.client.force_login(self.admin_user)

    @patch('notifications.utils.PushClient')
    def test_admin_send_push_targets_only_selected_device_token(self, mock_push_client):
        session = self.client.session
        session['selected_tokens'] = [self.selected_token.id]
        session.save()

        response = self.client.post(
            reverse('admin:notifications_devicetoken_send_push'),
            {
                'message': 'Selected device only',
                'data': '{}',
            }
        )

        self.assertRedirects(response, reverse('admin:notifications_devicetoken_changelist'))
        publish = mock_push_client.return_value.publish
        publish.assert_called_once()
        push_message = publish.call_args.args[0]
        self.assertEqual(push_message.to, self.selected_token.token)

        self.other_token.refresh_from_db()
        self.assertIsNone(self.other_token.last_used)

    @patch('notifications.tasks.send_push_notification')
    def test_chunked_task_can_target_device_token_ids(self, mock_send_push):
        mock_send_push.return_value = {
            'sent': 1,
            'failed': 0,
            'invalid_tokens': [],
        }

        send_push_notification_to_users_task(
            message='Selected device only',
            device_token_ids=[self.selected_token.id],
        )

        mock_send_push.assert_called_once_with(
            message='Selected device only',
            data=None,
            device_token_ids=[self.selected_token.id],
            kind='unclassified', notification_type='manual',
        )

    @patch('notifications.utils.PushClient')
    def test_staff_and_test_sends_ignore_switches_with_or_without_telemetry(self, client):
        TestDataFactory.create_profile(user=self.user, receive_prayer_updates_push_notifications=False,
                                       receive_upcoming_fast_push_notifications=False,
                                       receive_ongoing_fast_push_notifications=False)
        extra = DeviceToken.objects.bulk_create([
            DeviceToken(user=self.user, token=f'ExponentPushToken[manual-{i}]', device_type='ios')
            for i in range(100)
        ])
        publish = client.return_value.publish
        publish.return_value = {'status': 'ok'}
        api = APIClient()
        api.force_authenticate(self.user)
        for enabled in (False, True):
            with self.subTest(enabled=enabled), self.settings(NOTIFICATION_TELEMETRY_ENABLED=enabled):
                for selected in ([self.selected_token], [self.selected_token, *extra]):
                    publish.reset_mock()
                    session = self.client.session
                    session['selected_tokens'] = [device.pk for device in selected]
                    session.save()
                    self.client.post(reverse('admin:notifications_devicetoken_send_push'), {'message': 'Manual'})
                    self.assertCountEqual([call.args[0].to for call in publish.call_args_list],
                                          [device.token for device in selected])

                publish.reset_mock()
                self.client.post(reverse('admin:notifications_devicetoken_changelist'),
                                 {'action': 'send_test_notification', '_selected_action': self.selected_token.pk})
                self.assertEqual(publish.call_count, 102)
                publish.reset_mock()
                response = api.post(reverse('notifications:test-push-notification'))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(publish.call_count, 102)
