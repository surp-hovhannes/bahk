from celery import shared_task
from notifications.utils import TRANSPORT_ERROR_LIMIT, send_push_notification, telemetry_task_kwargs
from hub.models import Fast, Devotional, FastParticipation
from hub.models import Profile
from django.utils import timezone
from datetime import timedelta
from hub.models import User
from django.db.models import Min, Count, Q
from django.core.cache import cache
import logging
import time
from .constants import (
    DAILY_FAST_MESSAGE, UPCOMING_FAST_MESSAGE, ONGOING_FAST_MESSAGE,
    ONGOING_FAST_WITH_DEVOTIONAL_MESSAGE, FAST_NONJOIN_NUDGE_MESSAGE,
    ACTIVITY_FEED_NUDGE_MESSAGE, INACTIVE_FAST_MEMBER_MESSAGE,
    PRAYER_NUDGE_SINGLE_MESSAGE, PRAYER_NUDGE_MULTIPLE_MESSAGE,
)
from .utils import is_weekly_fast
from .models import PromoEmail
from .email_quota import (
    get_email_count as get_email_count,
    increment_email_count as increment_email_count,
    reserve_email_quota,
    release_email_quota,
)

# Shared re-engagement nudge deduplication: tasks 4 and 5 use the same key
# so a user only ever receives one re-engagement push per 7-day window.
_REENGAGEMENT_CACHE_KEY = 'bahk:reengagement_nudge:{user_id}'
_REENGAGEMENT_TTL = 7 * 24 * 60 * 60  # 7 days
_INACTIVITY_DAYS = 5
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.conf import settings
from django.urls import reverse
from django.core.signing import TimestampSigner
from django.core.cache import cache
logger = logging.getLogger(__name__)


@shared_task
def send_post_fast_encouragement_task(completed_on=None):
    """Encourage confirmed completers once per user, after the final local day."""
    from django.db import transaction
    from .models import PostFastEmailDelivery, PostFastEncouragementEmail

    # Keep the completion date when a rate-limited batch resumes after midnight.
    from datetime import date

    yesterday = (
        date.fromisoformat(completed_on)
        if completed_on
        else timezone.localdate() - timedelta(days=1)
    )
    fasts = Fast.objects.with_dates().filter(end_date=yesterday)
    sent = 0
    for fast in fasts.iterator():
        email_copy = PostFastEncouragementEmail.objects.filter(fast=fast).first()
        if not email_copy or not email_copy.message.strip() or not email_copy.subject.strip():
            continue
        # IN selects each profile once even if several periods completed.
        completed_profiles = FastParticipation.objects.completed(
            as_of=yesterday + timedelta(days=1),
        ).filter(fast=fast).values('profile_id')
        profiles = Profile.objects.filter(
            pk__in=completed_profiles, receive_promotional_emails=True, user__is_active=True,
        ).exclude(user__email='').select_related('user')
        for profile in profiles.iterator():
            quota_held = None
            try:
                # Serialize overlapping daily runs using the durable delivery row.
                with transaction.atomic():
                    delivery, _ = PostFastEmailDelivery.objects.get_or_create(
                        user=profile.user, fast=fast,
                    )
                    delivery = PostFastEmailDelivery.objects.select_for_update().get(pk=delivery.pk)
                    if delivery.sent_at is not None:
                        continue
                    if not profiles.filter(pk=profile.pk).exists():
                        continue
                    quota_held = reserve_email_quota()
                    if quota_held is None:
                        send_post_fast_encouragement_task.apply_async(
                            kwargs={'completed_on': yesterday.isoformat()},
                            countdown=settings.EMAIL_RATE_LIMIT_WINDOW,
                        )
                        return sent
                    token = TimestampSigner().sign(str(profile.user_id))
                    context = {
                        'name': profile.name or profile.user.first_name or 'friend',
                        'fast': fast,
                        'custom_message': email_copy.message,
                        'subject': email_copy.subject,
                        'site_url': settings.FRONTEND_URL,
                        'unsubscribe_url': (
                            f"{settings.BACKEND_URL}{reverse('notifications:unsubscribe')}?token={token}"
                        ),
                    }
                    html = render_to_string('email/post_fast_encouragement.html', context)
                    text = strip_tags(
                        render_to_string('email/post_fast_encouragement_body.html', context)
                    )
                    email = EmailMultiAlternatives(
                        email_copy.subject,
                        text,
                        f'Fast and Pray <{settings.EMAIL_HOST_USER}>', [profile.user.email],
                    )
                    email.attach_alternative(html, 'text/html')
                    if email.send() != 1:
                        continue
                    # Provider acceptance consumes quota even if the durable write fails.
                    quota_held = None
                    delivery.sent_at = timezone.now()
                    delivery.save(update_fields=['sent_at'])
                    sent += 1
            except Exception:
                logger.exception(
                    'Post-fast email failed for profile %s, fast %s', profile.pk, fast.pk,
                )
            finally:
                if quota_held is not None:
                    release_email_quota(quota_held)
    return sent


# TODO: These tasks are not functional if the app has more than one church with active fasts.
# We need to update the tasks to send notifications to all churches when there are multiple churches.

@shared_task
def send_push_notification_task(message, data=None, user_ids=None, notification_type=None, *, kind="unclassified"):
    """
    Send push notifications to a list of users by their IDs.

    This task is dispatched to a Celery worker so that large batches
    do not block the main task chain.

    Args:
        message (str): The notification message.
        data (dict, optional): Additional data payload.
        user_ids (list, optional): List of user IDs to send to.
        notification_type (str): Registered preference type or 'manual'.
    """
    from django.contrib.auth import get_user_model
    User = get_user_model()

    if not user_ids:
        logger.warning("send_push_notification_task called with no user_ids")
        return

    # Keep the old bulk sender's receipt/telemetry flush boundary. Fast and
    # weekly jobs retain their existing call-wide transport recovery budget.
    chunk_size = len(user_ids)
    if notification_type in ('encouragement', 'prayer_nudge', 'prayer_updates'):
        user_ids = list(dict.fromkeys(user_ids))
        chunk_size = 100

    result = None
    for start in range(0, len(user_ids), chunk_size):
        users = list(User.objects.filter(id__in=user_ids[start:start + chunk_size], is_active=True))
        if not users:
            continue
        batch = send_push_notification(
            message=message, data=data, users=users, notification_type=notification_type, kind=kind,
        )
        if result is None:
            result = batch
            continue

        for field in ('sent', 'failed', 'skipped', 'transport_errors_omitted'):
            result[field] += batch[field]
        result['success'] |= batch['success']
        result['circuit_open'] |= batch['circuit_open']
        result['invalid_tokens'].extend(batch['invalid_tokens'])
        result['errors'] = (result['errors'] + batch['errors'])[:TRANSPORT_ERROR_LIMIT]
        errors = result['transport_errors'] + batch['transport_errors']
        result['transport_errors'] = errors[:TRANSPORT_ERROR_LIMIT]
        result['transport_errors_omitted'] += max(0, len(errors) - TRANSPORT_ERROR_LIMIT)

    if result is None:
        logger.warning("send_push_notification_task: no active users found among %d targets", len(user_ids))
        return
    logger.info(
        "send_push_notification_task result: sent=%d, failed=%d, skipped=%d, circuit_open=%s",
        result.get('sent', 0),
        result.get('failed', 0),
        result.get('skipped', 0),
        result.get('circuit_open', False),
    )
    return result


@shared_task
def send_push_notification_to_users_task(message, data=None, user_ids=None, device_token_ids=None, *, kind="unclassified"):
    """
    Send manual pushes to selected device tokens in chunks of 100.

    This task is used by the admin interface when sending to more than 100
    device tokens so that the HTTP request does not time out.

    Args:
        message (str): The notification message to send.
        data (dict, optional): Additional data payload.
        user_ids (list): Legacy untyped jobs are accepted but suppressed.
        device_token_ids (list): List of DeviceToken IDs to send notifications to.
    """
    if not device_token_ids:
        logger.error("Push suppressed because legacy user jobs lack a notification type")
        return

    chunk_size = 100
    total_sent = 0
    total_failed = 0
    total_invalid = 0
    total_skipped = 0
    circuit_open = False

    for i in range(0, len(device_token_ids), chunk_size):
        result = send_push_notification(
            message=message,
            data=data,
            notification_type='manual',
            device_token_ids=device_token_ids[i:i + chunk_size],
            kind=kind,
        )
        total_sent += result['sent']
        total_failed += result['failed']
        total_skipped += result.get('skipped', 0)
        circuit_open = circuit_open or result.get('circuit_open', False)
        total_invalid += len(result.get('invalid_tokens', []))

    logger.info(
        "Chunked push notification complete: sent=%d, failed=%d, invalid_tokens=%d, total_targets=%d, skipped=%d, circuit_open=%s",
        total_sent, total_failed, total_invalid, len(device_token_ids), total_skipped, circuit_open
    )

@shared_task
def send_promo_email_task(promo_id, batch_start_index=0):
    """
    Send a promotional email to all eligible recipients based on the email's targeting options.
    Implements rate limiting to ensure emails are sent within the configured hourly limit.
    
    Args:
        promo_id: ID of the PromoEmail to send
        batch_start_index: Index to start processing from (for batch continuation)
    """
    # Create a lock key for this specific promo to prevent concurrent execution
    lock_key = f'promo_task_lock:{promo_id}'
    lock_timeout = 3600  # 1 hour timeout
    
    # Try to acquire lock atomically
    if not cache.add(lock_key, True, timeout=lock_timeout):
        logger.warning(f"Task for promo {promo_id} is already running, skipping duplicate execution")
        return
    
    try:
        promo = PromoEmail.objects.get(id=promo_id)
        
        # Atomically update status to SENDING if not already in a final state
        from django.db import transaction
        with transaction.atomic():
            # Re-fetch with select_for_update to prevent race conditions
            promo = PromoEmail.objects.select_for_update().get(id=promo_id)
            
            # Check if another task already completed this promo
            if promo.status in [PromoEmail.SENT, PromoEmail.FAILED, PromoEmail.CANCELED]:
                logger.info(f"Promo {promo_id} already completed with status {promo.status}, skipping")
                return
                    
            # Update status to sending only if it's not already sending
            if promo.status != PromoEmail.SENDING:
                promo.status = PromoEmail.SENDING
                promo.save()
        
        # Implement caching for user IDs
        cache_key = f'promo:{promo_id}:user_ids'
        user_ids = cache.get(cache_key)
        if user_ids is None:
            target_users = get_target_users(promo)
            if not target_users.exists():
                logger.warning(f"No eligible recipients found for promotional email ID {promo_id}: {promo.title}")
                # Set status to FAILED if no recipients are found, as per test requirements.
                promo.status = PromoEmail.FAILED 
                promo.save()
                return
            user_ids = list(target_users.values_list('id', flat=True))
            cache.set(cache_key, user_ids, timeout=86400)  # Cache for 24 hours
        
        # Get total users count 
        total_users = len(user_ids)
        
        # Validate batch_start_index
        if batch_start_index >= total_users:
            logger.warning(f"batch_start_index {batch_start_index} >= total_users {total_users}, marking as completed")
            promo.status = PromoEmail.SENT
            promo.sent_at = timezone.now()
            promo.save()
            cache.delete(cache_key)
            return
        
        # Get users for the current batch - preserve exact order from cached user_ids
        batch_user_ids = user_ids[batch_start_index:]
        # Create a mapping to preserve the exact order from user_ids
        users_dict = {user.id: user for user in User.objects.filter(id__in=batch_user_ids)}
        users_to_process = [users_dict[user_id] for user_id in batch_user_ids if user_id in users_dict]
        
        # Prepare email content
        from_email = f"Fast and Pray <{settings.EMAIL_HOST_USER}>"
        
        # Track success and failure counts
        success_count = 0
        failure_count = 0
        rate_limited = False  # Indicates if we paused due to rate limiting
        processed_count = 0  # Track how many we've processed in this batch
        
        # Create signer for unsubscribe tokens
        signer = TimestampSigner()
        
        # Process users starting from batch_start_index
        for current_user_index, user in enumerate(users_to_process):
            # Calculate actual position in original user_ids list
            actual_index = batch_start_index + current_user_index
            
            # Ensure user has an email address and is active
            if not user.email or not user.is_active:
                logger.warning(f"Skipping user {user.id} for promo {promo_id} due to missing email or inactive status.")
                failure_count += 1  # Count inactive/no-email users as failures for this send attempt
                processed_count += 1
                continue
                
            quota_held = None
            try:
                quota_held = reserve_email_quota()
                if quota_held is None:
                    logger.warning(
                        "Email quota unavailable (limit %d per %d seconds). "
                        "Processed %d/%d users. Rescheduling remaining users.",
                        settings.EMAIL_RATE_LIMIT,
                        settings.EMAIL_RATE_LIMIT_WINDOW,
                        actual_index,
                        total_users
                    )
                    # Calculate the correct next batch start index
                    next_batch_start = actual_index
                    if not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
                        # Schedule the next batch automatically in non-eager mode
                        send_promo_email_task.apply_async(
                            args=[promo_id],
                            kwargs={'batch_start_index': next_batch_start},
                            countdown=settings.EMAIL_RATE_LIMIT_WINDOW
                        )
                    # Mark that we paused due to rate limiting
                    rate_limited = True
                    break

                # Create unsubscribe URL for this user
                unsubscribe_token = signer.sign(str(user.id))
                unsubscribe_url = f"{settings.BACKEND_URL}{reverse('notifications:unsubscribe')}?token={unsubscribe_token}"
                
                # Prepare email content with user context
                context = {
                    'user': user,
                    'title': promo.title,
                    'email_content': promo.content_html,
                    'unsubscribe_url': unsubscribe_url,
                    'site_url': settings.FRONTEND_URL
                }
                
                html_content = render_to_string('email/promotional_email.html', context)
                text_content = promo.content_text or strip_tags(html_content)
                
                # Create and send email
                email = EmailMultiAlternatives(
                    promo.subject,
                    text_content,
                    from_email,
                    [user.email]
                )
                email.attach_alternative(html_content, "text/html")
                
                # Add a configurable delay to respect API rate limits
                api_delay = getattr(settings, 'EMAIL_API_DELAY_SECONDS', 1.0)
                time.sleep(api_delay)
                
                if email.send() != 1:
                    failure_count += 1
                    processed_count += 1
                    continue
                # Provider acceptance consumes quota even if later DB writes fail.
                quota_held = None
                success_count += 1
                processed_count += 1
                
            except Exception as e:
                error_message = str(e)
                
                # Check if it's a Mailgun rate limit error
                if "420" in error_message or "429" in error_message or "rate limit" in error_message.lower():
                    logger.warning(f"Mailgun rate limit hit for user {user.id} ({user.email}): {error_message}")
                    # Calculate the correct next batch start index for Mailgun rate limit
                    next_batch_start = actual_index
                    remaining_users_count = total_users - actual_index
                    if remaining_users_count > 0 and not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
                        logger.info(f"Rescheduling {remaining_users_count} remaining users due to Mailgun rate limit")
                        send_promo_email_task.apply_async(
                            args=[promo_id],
                            kwargs={'batch_start_index': next_batch_start},
                            countdown=7200  # Wait 2 hours before retrying when hitting Mailgun limits
                        )
                    rate_limited = True
                    break
                else:
                    logger.error(f"Failed to send promotional email {promo_id} to user {user.id} ({user.email}): {error_message}")
                    failure_count += 1
                    processed_count += 1
            finally:
                if quota_held is not None:
                    release_email_quota(quota_held)

        # Determine final status based on whether we rate limited
        if not rate_limited and (batch_start_index + processed_count) >= total_users:
            # All intended recipients processed
            if success_count == 0 and failure_count > 0:
                # All attempts failed (e.g., send errors or skipped users)
                promo.status = PromoEmail.FAILED
                promo.save()
            else:
                # At least some succeeded - mark as SENT
                promo.status = PromoEmail.SENT
                promo.sent_at = timezone.now()
                promo.save()
            # Clean up cache after completion
            cache.delete(cache_key)
            logger.info(
                "Completed sending promotional email '%s' (ID: %d). Total Success: %d, Total Failed: %d",
                promo.title,
                promo_id,
                success_count,
                failure_count
            )
        elif rate_limited:
            # Some emails remain queued – keep status as SENDING and log info
            logger.info(
                "Rate limit reached for '%s' (ID: %d). Processed %d/%d users in this batch. Remaining emails queued for next batch.",
                promo.title,
                promo_id,
                batch_start_index + processed_count,
                total_users
            )

        # Log a summary of this batch execution
        logger.info(
            "Batch completed for promotional email '%s' (ID: %d). Batch Success: %d, Batch Failed: %d, Processed: %d/%d",
            promo.title,
            promo_id,
            success_count,
            failure_count,
            batch_start_index + processed_count,
            total_users
        )
        
    except PromoEmail.DoesNotExist:
        logger.error(f"Promotional email with ID {promo_id} not found for sending")
    except Exception as e:
        logger.exception(f"Unhandled error in send_promo_email_task for promo_id {promo_id}: {str(e)}") # Use logger.exception
        # Clean up cache in exception handlers
        cache_key = f'promo:{promo_id}:user_ids'
        cache.delete(cache_key)
        try:
            # Attempt to mark as failed if an unexpected error occurs
            promo = PromoEmail.objects.get(id=promo_id)
            if promo.status == PromoEmail.SENDING:
                 promo.status = PromoEmail.FAILED
                 promo.save()
        except PromoEmail.DoesNotExist:
             pass # Already logged above
        except Exception as inner_e:
             logger.error(f"Failed to mark promo {promo_id} as FAILED after outer exception: {inner_e}")
    finally:
        # Always release the lock
        cache.delete(lock_key)

def get_target_users(promo):
    """Helper function to get eligible users for a promotional email."""
    if promo.selected_users.exists():
        # If specific users are selected, use them as the audience before opt-out filtering.
        users = promo.selected_users.all()
        if promo.exclude_unsubscribed:
            users = users.exclude(profile__receive_promotional_emails=False)

        logger.info(f"PromoEmail {promo.id}: Sending to {users.count()} specifically selected users.")
        return users

    profiles = Profile.objects.all()
    
    if not promo.all_users:
        if promo.church_filter:
            profiles = profiles.filter(church=promo.church_filter)
        
        if promo.joined_fast:
            profiles = profiles.filter(fasts=promo.joined_fast)
    
    if promo.exclude_unsubscribed:
        profiles = profiles.filter(receive_promotional_emails=True)

    users = User.objects.filter(profile__in=profiles).distinct()
    logger.info(f"PromoEmail {promo.id}: Sending to {users.count()} users based on filters.")
    
    return users

def _fast_push_data(fast):
    return {"screen": f"fast/{fast.id}", "fast_id": fast.id, "fast_name": fast.name}


def _fast_reminder_groups(fasts):
    """Choose one eligible membership per user, preferring non-weekly fasts then lower IDs."""
    candidates = {fast.pk: fast for fast in fasts}
    weekly = {pk for pk, fast in candidates.items() if is_weekly_fast(fast)}
    memberships = Profile.objects.filter(fasts__in=candidates).values_list(
        'user_id', 'fasts__pk', 'include_weekly_fasts_in_notifications',
    )
    choices = {}
    for user_id, fast_id, opted_in in memberships.iterator():
        if fast_id in weekly and not opted_in:
            continue
        rank = (fast_id in weekly, fast_id)
        if user_id not in choices or rank < choices[user_id]:
            choices[user_id] = rank

    groups = {}
    for user_id, (_, fast_id) in choices.items():
        groups.setdefault(fast_id, []).append(user_id)
    for fast_id, user_ids in groups.items():
        yield candidates[fast_id], user_ids


def _queue_fast_pushes(notification_type, batches):
    failed = []
    for message, data, user_ids in batches:
        try:
            send_push_notification_task.delay(message, data, user_ids, notification_type)
        except Exception:
            failed.append(data['fast_id'])
            logger.exception('Failed to queue %s for fast %s', notification_type, data['fast_id'])
        else:
            logger.info('Queued %s for fast %s for %s users', notification_type, data['fast_id'], len(user_ids))
    # Retrying this task would also replay the successful groups.
    if failed:
        raise RuntimeError(f'Failed to queue {notification_type} for fast IDs {failed}')


@shared_task
def send_upcoming_fast_push_notification_task():
    target = timezone.now().date() + timedelta(days=3)
    fasts = Fast.objects.annotate(first_day=Min('days__date')).filter(first_day=target)
    _queue_fast_pushes('upcoming_fast', (
        (UPCOMING_FAST_MESSAGE.replace('{fast_name}', fast.name, 1), _fast_push_data(fast), user_ids)
        for fast, user_ids in _fast_reminder_groups(fasts)
    ))


def _ongoing_fast_batches(today):
    groups = dict(_fast_reminder_groups(Fast.objects.filter(days__date=today)))
    titles = {}
    devotionals = Devotional.objects.filter(
        day__date=today, day__fast__in=groups, language_code='en',
    ).order_by('order', 'pk')
    for fast_id, title in devotionals.values_list('day__fast_id', 'video__title'):
        titles.setdefault(fast_id, title)

    for fast, user_ids in groups.items():
        title = titles.get(fast.pk)
        if title:
            message = ONGOING_FAST_WITH_DEVOTIONAL_MESSAGE.replace(
                '{fast_name}', fast.name, 1
            ).replace('{devotional_title}', title, 1)
        else:
            message = ONGOING_FAST_MESSAGE.replace('{fast_name}', fast.name, 1)
        yield message, _fast_push_data(fast), user_ids


@shared_task
def send_ongoing_fast_push_notification_task():
    _queue_fast_pushes('ongoing_fast', _ongoing_fast_batches(timezone.now().date()))


def _daily_fast_batches(today):
    fasts = Fast.objects.filter(days__date=today).distinct()
    by_church = {}
    for fast in sorted(fasts, key=lambda fast: (is_weekly_fast(fast), fast.pk)):
        by_church.setdefault(fast.church_id, fast)

    weekly_churches = {pk for pk, fast in by_church.items() if is_weekly_fast(fast)}
    profiles = Profile.objects.filter(church_id__in=by_church).exclude(
        church_id__in=weekly_churches, include_weekly_fasts_in_notifications=False,
    )
    groups = {}
    for church_id, user_id in profiles.values_list('church_id', 'user_id').iterator():
        groups.setdefault(church_id, []).append(user_id)

    for church_id, user_ids in groups.items():
        fast = by_church[church_id]
        yield DAILY_FAST_MESSAGE.replace('{fast_name}', fast.name, 1), _fast_push_data(fast), user_ids


@shared_task
def send_daily_fast_push_notification_task():
    _queue_fast_pushes('daily_fast', _daily_fast_batches(timezone.now().date()))


def _culmination_feast_batches(today):
    fasts = Fast.objects.filter(culmination_feast_date=today)
    eligible = {fast.pk: fast for fast in fasts if not is_weekly_fast(fast)}
    memberships = Profile.objects.filter(
        fasts__in=eligible, receive_ongoing_fast_push_notifications=True,
    ).values_list('fasts__pk', 'user_id')
    groups = {}
    for fast_id, user_id in memberships.iterator():
        groups.setdefault(fast_id, []).append(user_id)

    for fast_id, user_ids in groups.items():
        fast = eligible[fast_id]
        # Determine the message content
        if fast.culmination_feast_salutation:
            message = fast.culmination_feast_salutation
        elif fast.culmination_feast:
            message = f"Today we celebrate {fast.culmination_feast}"
        else:
            # Fallback if neither salutation nor feast name exists
            message = "Today is a special feast day!"
        
        # Prepare notification data
        data = {
            **_fast_push_data(fast),
            "culmination_feast": fast.culmination_feast or "",
        }
        yield message, data, user_ids


@shared_task
def send_culmination_feast_push_notification_task():
    _queue_fast_pushes('culmination_feast', _culmination_feast_batches(timezone.now().date()))


@shared_task
def send_weekly_prayer_request_push_notification_task():
    """
    Send weekly push notifications about available prayer requests.

    This task sends a notification to users about how many prayer requests
    they can participate in this week (i.e., *active approved* requests they
    have not accepted yet).

    Users are only notified if they have at least one unaccepted request.

    This task should run weekly on Sunday at 6:00 PM.
    """
    from prayers.models import PrayerRequest
    from prayers.models import PrayerRequestAcceptance
    from notifications.constants import WEEKLY_PRAYER_REQUEST_MESSAGE
    from django.db.models import Count

    # Get all active approved prayer requests
    active_requests = PrayerRequest.objects.get_active_approved()

    if not active_requests.exists():
        logger.info("Push Notification: No active prayer requests found for weekly notification")
        return

    total_active_requests = active_requests.count()

    # Get users with active profiles and preference enabled
    users_with_preferences = User.objects.filter(
        is_active=True,
        profile__isnull=False,
        profile__receive_weekly_prayer_request_push_notifications=True,
    ).select_related('profile')

    if not users_with_preferences.exists():
        logger.info("Push Notification: No users with weekly prayer request notifications enabled")
        return

    # Compute accepted active requests per user in a single query
    accepted_counts_by_user_id = {
        row["user_id"]: row["accepted_count"]
        for row in PrayerRequestAcceptance.objects.filter(
            prayer_request__in=active_requests,
            user__in=users_with_preferences,
        )
        .values("user_id")
        .annotate(accepted_count=Count("prayer_request_id", distinct=True))
    }

    # Group recipients by their personalized unaccepted count so we can send
    # one notification per distinct count value (avoids per-user sends).
    users_by_unaccepted_count = {}
    total_users_to_notify = 0

    for user in users_with_preferences:
        accepted_count = accepted_counts_by_user_id.get(user.id, 0)
        unaccepted_count = max(total_active_requests - accepted_count, 0)

        if unaccepted_count <= 0:
            continue

        users_by_unaccepted_count.setdefault(unaccepted_count, []).append(user)
        total_users_to_notify += 1

    if total_users_to_notify == 0:
        logger.info("Push Notification: No users with unaccepted prayer requests")
        return

    # Deep link payload to prayer requests screen
    data = {
        "screen": "prayer-requests"
    }

    # Send notifications grouped by personalized count
    for unaccepted_count, users_to_notify in users_by_unaccepted_count.items():
        plural_suffix = "" if unaccepted_count == 1 else "s"
        verb = "is" if unaccepted_count == 1 else "are"
        message = WEEKLY_PRAYER_REQUEST_MESSAGE.format(
            count=unaccepted_count,
            verb=verb,
            plural_suffix=plural_suffix,
        )

        send_push_notification_task.delay(
            message,
            data,
            [u.id for u in users_to_notify],
            'weekly_prayer_requests',
        )

    logger.info(
        f'Push Notification: Weekly prayer request notification sent to '
        f'{total_users_to_notify} users ({total_active_requests} total active requests)'
    )


@shared_task
def send_fast_nonjoin_nudge_task():
    """
    On days 2, 10, and 20 of an active fast, nudge church members who haven't joined.

    Message: "Join X others participating in the FAST NAME"
    Deep link: fast/{id}
    No per-user deduplication — three nudges across the fast period is intentional.
    """
    today = timezone.now().date()
    nudge_days = {2, 10, 20}

    active_fasts = Fast.objects.filter(days__date=today).prefetch_related('days').distinct()

    for fast in active_fasts:
        start_date = (
            fast.days.order_by('date').values_list('date', flat=True).first()
        )
        if not start_date:
            continue

        days_elapsed = (today - start_date).days
        current_day = days_elapsed if fast.has_day_zero else days_elapsed + 1

        if current_day not in nudge_days:
            continue

        participant_count = fast.profiles.count()
        if participant_count == 0:
            continue

        non_joiners = User.objects.filter(
            profile__church=fast.church,
            profile__receive_encouragement_push_notifications=True,
            is_active=True,
        ).exclude(profile__fasts=fast)

        user_ids = list(non_joiners.values_list('id', flat=True))
        if not user_ids:
            continue

        message = FAST_NONJOIN_NUDGE_MESSAGE.replace(
            '{count}', str(participant_count), 1,
        ).replace(
            '{fast_name}', str(fast.name), 1,
        )
        send_push_notification_task.delay(
            message=message,
            data={'screen': f'fast/{fast.id}'},
            user_ids=user_ids,
            notification_type='encouragement',
            **telemetry_task_kwargs('nudge_nonjoin'),
        )
        logger.info(
            f'Push Notification: Non-joiner nudge for {fast.name} (day {current_day}) '
            f'sent to {len(user_ids)} users'
        )


@shared_task
def send_inactive_fast_member_nudge_task():
    """
    Nudge users who joined an active fast but haven't opened the app in 5+ days.

    Uses a shared Redis key with send_activity_feed_nudge_task so a user only
    receives one re-engagement push per 7-day window regardless of which task fires.

    Runs at 10 AM — before the activity feed nudge at 11 AM — so the fast-context
    message takes priority when both conditions apply.
    """
    from events.models import Event, EventType

    today = timezone.now().date()
    cutoff = timezone.now() - timedelta(days=_INACTIVITY_DAYS)

    active_fasts = Fast.objects.filter(days__date=today).distinct()
    if not active_fasts.exists():
        logger.info('Push Notification: No active fasts for inactive member nudge')
        return

    recently_active_ids = set(
        Event.objects.filter(
            event_type__code__in=[EventType.APP_OPEN, EventType.SESSION_START],
            timestamp__gte=cutoff,
            user__isnull=False,
        ).values_list('user_id', flat=True).distinct()
    )

    total_sent = 0
    for fast in active_fasts:
        inactive_joined = list(
            User.objects.filter(
                profile__fasts=fast,
                profile__receive_encouragement_push_notifications=True,
                is_active=True,
            ).exclude(id__in=recently_active_ids).values_list('id', flat=True)
        )

        if not inactive_joined:
            continue

        cache_keys = {uid: _REENGAGEMENT_CACHE_KEY.format(user_id=uid) for uid in inactive_joined}
        cached = cache.get_many(list(cache_keys.values()))
        eligible_ids = [uid for uid, key in cache_keys.items() if key not in cached]

        if not eligible_ids:
            continue

        send_push_notification_task.delay(
            message=INACTIVE_FAST_MEMBER_MESSAGE.replace('{fast_name}', str(fast.name), 1),
            data={'screen': f'fast/{fast.id}'},
            user_ids=eligible_ids,
            notification_type='encouragement',
            **telemetry_task_kwargs('nudge_inactive'),
        )
        cache.set_many({cache_keys[uid]: True for uid in eligible_ids}, timeout=_REENGAGEMENT_TTL)
        total_sent += len(eligible_ids)

    logger.info(f'Push Notification: Inactive fast member nudge sent to {total_sent} users')


@shared_task
def send_activity_feed_nudge_task():
    """
    Nudge users with 5+ unread activity feed items who haven't opened the app in 5+ days.

    Uses the same Redis key as send_inactive_fast_member_nudge_task so a user only
    receives one re-engagement push per 7-day window.

    Runs at 11 AM — after the inactive fast member nudge at 10 AM.
    """
    from events.models import Event, EventType

    cutoff = timezone.now() - timedelta(days=_INACTIVITY_DAYS)
    unread_threshold = 5

    recently_active_ids = set(
        Event.objects.filter(
            event_type__code__in=[EventType.APP_OPEN, EventType.SESSION_START],
            timestamp__gte=cutoff,
            user__isnull=False,
        ).values_list('user_id', flat=True).distinct()
    )

    users_with_enough_unread = (
        User.objects.filter(is_active=True, profile__receive_encouragement_push_notifications=True)
        .annotate(
            unread_count=Count(
                'activity_feed_items',
                filter=Q(activity_feed_items__is_read=False),
            )
        )
        .filter(unread_count__gte=unread_threshold)
        .exclude(id__in=recently_active_ids)
    )

    total_sent = 0
    for user in users_with_enough_unread:
        cache_key = _REENGAGEMENT_CACHE_KEY.format(user_id=user.id)
        if cache.get(cache_key):
            continue

        send_push_notification_task.delay(
            message=ACTIVITY_FEED_NUDGE_MESSAGE.format(count=user.unread_count),
            data={'screen': 'activity'},
            user_ids=[user.id],
            notification_type='encouragement',
            **telemetry_task_kwargs('nudge_activity_feed'),
        )
        cache.set(cache_key, True, timeout=_REENGAGEMENT_TTL)
        total_sent += 1

    logger.info(f'Push Notification: Activity feed nudge sent to {total_sent} users')


@shared_task
def send_prayer_acceptance_nudge_task():
    """
    Remind users who accepted a prayer request but haven't logged a prayer for it
    in the last 2 days.

    - 1 overdue request  → generic message, deep links to prayer-request/{id}
    - 2+ overdue requests → grouped message, deep links to prayer-requests screen

    Deduplication: one nudge per user per day via a 24-hour Redis cache key.
    Auto-acceptances (requester's own request) are excluded.
    """
    from prayers.models import PrayerRequest, PrayerRequestAcceptance, PrayerRequestPrayerLog
    from django.db.models import Exists, OuterRef

    _PRAYER_NUDGE_CACHE_KEY = 'bahk:prayer_nudge:{user_id}'
    _PRAYER_NUDGE_TTL = 24 * 60 * 60  # 24 hours
    _PRAYER_NUDGE_WINDOW_DAYS = 2

    # Django converts accepted_at to local time, but mark_prayed stores UTC dates.
    now = timezone.now()
    window = timedelta(days=_PRAYER_NUDGE_WINDOW_DAYS)
    acceptance_cutoff = timezone.localdate(now) - window
    prayer_cutoff = now.date() - window

    active_requests = PrayerRequest.objects.get_active_approved()

    # Subquery: did this user log a prayer for this request within the nudge window?
    recent_prayer = PrayerRequestPrayerLog.objects.filter(
        prayer_request=OuterRef('prayer_request'),
        user=OuterRef('user'),
        prayed_on_date__gte=prayer_cutoff,
    )

    # Acceptances for active requests where the user hasn't prayed recently.
    # Exclude auto-acceptances (counts_for_milestones=False means requester's own).
    # Only consider acceptances that are at least 2 days old to respect the grace period.
    overdue = (
        PrayerRequestAcceptance.objects.filter(
            prayer_request__in=active_requests,
            counts_for_milestones=True,
            user__is_active=True,
            user__profile__receive_prayer_nudge_push_notifications=True,
            accepted_at__date__lte=acceptance_cutoff,
        )
        .annotate(recently_prayed=Exists(recent_prayer))
        .filter(recently_prayed=False)
        .select_related('user', 'prayer_request')
    )

    # Group overdue acceptances by user
    by_user = {}
    for acceptance in overdue:
        by_user.setdefault(acceptance.user_id, []).append(acceptance.prayer_request)

    total_sent = 0
    for user_id, requests in by_user.items():
        cache_key = _PRAYER_NUDGE_CACHE_KEY.format(user_id=user_id)
        if cache.get(cache_key):
            continue

        count = len(requests)
        if count == 1:
            pr = requests[0]
            message = PRAYER_NUDGE_SINGLE_MESSAGE
            data = {'screen': f'prayer-request/{pr.id}'}
        else:
            message = PRAYER_NUDGE_MULTIPLE_MESSAGE.format(count=count)
            data = {'screen': 'prayer-requests'}

        send_push_notification_task.delay(
            message=message,
            data=data,
            user_ids=[user_id],
            notification_type='prayer_nudge',
            **telemetry_task_kwargs('nudge_prayer_acceptance'),
        )
        cache.set(cache_key, True, timeout=_PRAYER_NUDGE_TTL)
        total_sent += 1

    logger.info(f'Push Notification: Prayer acceptance nudge sent to {total_sent} users')


@shared_task(soft_time_limit=210, time_limit=240)
def collect_push_receipts_task():
    from .receipts import collect_receipts

    collect_receipts()
