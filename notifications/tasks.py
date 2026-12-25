from celery import shared_task
from notifications.utils import TRANSPORT_ERROR_LIMIT, send_push_notification, telemetry_task_kwargs
from hub.models import Fast, Devotional, FastParticipation
from hub.models import Profile
from django.utils import timezone
from datetime import timedelta
from collections import defaultdict
from contextlib import contextmanager
from .delivery import CLAIM_LIFETIME, audience, awake, claim_day, claim_encouragement, local_now, ready_updates
from hub.models import User
from django.db.models import Min, Count, Q
import logging
import time
from .constants import (
    DAILY_FAST_MESSAGE, UPCOMING_FAST_MESSAGE, ONGOING_FAST_MESSAGE,
    ONGOING_FAST_WITH_DEVOTIONAL_MESSAGE, FAST_NONJOIN_NUDGE_MESSAGE,
    ACTIVITY_FEED_NUDGE_MESSAGE, INACTIVE_FAST_MEMBER_MESSAGE,
    PRAYER_NUDGE_SINGLE_MESSAGE, PRAYER_NUDGE_MULTIPLE_MESSAGE,
)
from .utils import is_weekly_fast
from .models import PromoEmail, PushDelivery
from .email_quota import (
    get_email_count as get_email_count,
    increment_email_count as increment_email_count,
    reserve_email_quota,
    release_email_quota,
)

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


@shared_task
def send_push_notification_task(
    message, data=None, user_ids=None, notification_type=None, *, kind="unclassified", claim_ids=None,
):
    """
    Send push notifications to a list of users by their IDs.

    This task is dispatched to a Celery worker so that large batches
    do not block the main task chain.

    Args:
        message (str): The notification message.
        data (dict, optional): Additional data payload.
        user_ids (list, optional): List of user IDs to send to.
        notification_type (str): Registered preference type or 'manual'.
        claim_ids (list, optional): PushDelivery IDs. Only people with a recent unsent claim get the push.
    """
    from django.contrib.auth import get_user_model
    User = get_user_model()

    if not user_ids:
        logger.warning("send_push_notification_task called with no user_ids")
        return

    claims = None
    if claim_ids is not None:
        claims = dict(PushDelivery.objects.filter(
            pk__in=claim_ids, pending=True, created_at__gt=timezone.now() - CLAIM_LIFETIME,
        ).values_list('user_id', 'pk'))
        user_ids = [uid for uid in user_ids if uid in claims]
        if not user_ids:
            logger.warning("send_push_notification_task: claims already used or too old")
            return

    # Keep the old bulk sender's receipt/telemetry flush boundary. Fast and
    # weekly jobs retain their existing call-wide transport recovery budget.
    chunk_size = len(user_ids)
    if notification_type in ('encouragement', 'prayer_nudge', 'prayer_updates'):
        user_ids = list(dict.fromkeys(user_ids))
        chunk_size = 100

    result = None
    for start in range(0, len(user_ids), chunk_size):
        users = User.objects.filter(id__in=user_ids[start:start + chunk_size], is_active=True)
        if notification_type and notification_type != 'manual':
            now = timezone.now()
            users = [u for u in users.select_related('profile')
                     if awake(local_now(now, getattr(getattr(u, 'profile', None), 'timezone', None)))]
        else:
            users = list(users)
        if not users:
            continue
        batch = send_push_notification(
            message=message, data=data, users=users, notification_type=notification_type, kind=kind, claims=claims,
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


def _fast_reminder_groups(fasts, users):
    """Choose one eligible membership per user, preferring non-weekly fasts then lower IDs."""
    candidates = {fast.pk: fast for fast in fasts}
    weekly = {pk for pk, fast in candidates.items() if is_weekly_fast(fast)}
    memberships = Profile.objects.filter(fasts__in=candidates, user_id__in=users).values_list(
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


@contextmanager
def release_on_failure(ids):
    try:
        yield
    except Exception:
        # The queue may have taken the job anyway. If its worker already sent, keep
        # the claim. Otherwise that job finds no claim, and a later run can retry.
        PushDelivery.objects.filter(pk__in=ids, pending=True).delete()
        raise


def _claim_ids(claims):
    return [str(pk) for pk in claims.values()]


def _queue_fast_pushes(notification_type, batches):
    now = timezone.now()
    failed = []
    for day, users in audience(notification_type, now).items():
        for message, data, candidates in batches(day, users):
            claims = claim_day(notification_type, day, candidates, now)
            if not claims:
                continue
            try:
                with release_on_failure(claims.values()):
                    send_push_notification_task.delay(
                        message, data, list(claims), notification_type, claim_ids=_claim_ids(claims),
                    )
            except Exception:
                failed.append(data['fast_id'])
                logger.exception('Failed to queue %s for fast %s', notification_type, data['fast_id'])
    if failed:
        raise RuntimeError(f'Failed to queue {notification_type} for fast IDs {failed}')


@shared_task
def send_upcoming_fast_push_notification_task():
    _queue_fast_pushes('upcoming_fast', _upcoming_fast_batches)


def _upcoming_fast_batches(today, users):
    target = today + timedelta(days=3)
    fasts = Fast.objects.annotate(first_day=Min('days__date')).filter(first_day=target)
    return (
        (UPCOMING_FAST_MESSAGE.replace('{fast_name}', fast.name, 1), _fast_push_data(fast), user_ids)
        for fast, user_ids in _fast_reminder_groups(fasts, users)
    )


def _ongoing_fast_batches(today, users):
    groups = dict(_fast_reminder_groups(Fast.objects.filter(days__date=today), users))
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
    _queue_fast_pushes('ongoing_fast', _ongoing_fast_batches)


def _daily_fast_batches(today, users):
    fasts = Fast.objects.filter(days__date=today).distinct()
    by_church = {}
    for fast in sorted(fasts, key=lambda fast: (is_weekly_fast(fast), fast.pk)):
        by_church.setdefault(fast.church_id, fast)

    weekly_churches = {pk for pk, fast in by_church.items() if is_weekly_fast(fast)}
    profiles = Profile.objects.filter(church_id__in=by_church, user_id__in=users).exclude(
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
    _queue_fast_pushes('daily_fast', _daily_fast_batches)


def _culmination_feast_batches(today, users):
    fasts = Fast.objects.filter(culmination_feast_date=today)
    eligible = {fast.pk: fast for fast in fasts if not is_weekly_fast(fast)}
    memberships = Profile.objects.filter(
        fasts__in=eligible, user_id__in=users,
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
    _queue_fast_pushes('culmination_feast', _culmination_feast_batches)


@shared_task
def send_weekly_prayer_request_push_notification_task():
    from prayers.models import PrayerRequest, PrayerRequestAcceptance
    from notifications.constants import WEEKLY_PRAYER_REQUEST_MESSAGE

    now = timezone.now()
    for day, users in audience('weekly_prayer_requests', now).items():
        active = PrayerRequest.objects.get_active_approved()
        total = active.count()
        if not total:
            return
        accepted = dict(PrayerRequestAcceptance.objects.filter(
            prayer_request__in=active, user_id__in=users,
        ).values('user_id').annotate(n=Count('prayer_request_id', distinct=True)).values_list('user_id', 'n'))
        counts = {uid: total - accepted.get(uid, 0) for uid in users if accepted.get(uid, 0) < total}
        claims = claim_day('weekly_prayer_requests', day, counts, now)
        with release_on_failure(claims.values()):
            for count, group in claimed_groups(claims, counts):
                message = WEEKLY_PRAYER_REQUEST_MESSAGE.format(
                    count=count, verb='is' if count == 1 else 'are', plural_suffix='' if count == 1 else 's',
                )
                send_push_notification_task.delay(
                    message, {'screen': 'prayer-requests'}, list(group), 'weekly_prayer_requests',
                    claim_ids=_claim_ids(group),
                )


def claimed_groups(claims, keys):
    """Group after bulk claiming. On failure release this and all unqueued groups."""
    groups = defaultdict(dict)
    for uid, pk in claims.items():
        groups[keys[uid]][uid] = pk
    for key, group in groups.items():
        yield key, group
        for uid in group:
            del claims[uid]


@shared_task
def send_fast_nonjoin_nudge_task():
    now = timezone.now()
    for day, users in audience('encouragement', now, window='nudge_nonjoin').items():
        _nonjoin(day, users, now)


def _nonjoin(today, users, now):
    nudge_days = {2, 10, 20}

    active_fasts = Fast.objects.annotate(first_day=Min('days__date')).filter(days__date=today).distinct()

    for fast in active_fasts:
        days_elapsed = (today - fast.first_day).days
        current_day = days_elapsed if fast.has_day_zero else days_elapsed + 1

        if current_day not in nudge_days:
            continue

        participant_count = fast.profiles.count()
        if participant_count == 0:
            continue

        non_joiners = User.objects.filter(
            profile__church_id=fast.church_id, pk__in=users,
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
        queue_encouragement('nudge_nonjoin', user_ids, now, message, f'fast/{fast.id}')


def queue_encouragement(kind, users, now, message, screen, event=None):
    claims = claim_encouragement(kind, users, now, event)
    if claims:
        with release_on_failure(claims.values()):
            send_push_notification_task.delay(
                message=message, data={'screen': screen}, user_ids=list(claims),
                claim_ids=_claim_ids(claims), notification_type='encouragement', **telemetry_task_kwargs(kind),
            )


def _inactive_users(now):
    from events.models import Event, EventType

    recent = Event.objects.filter(
        event_type__code__in=[EventType.APP_OPEN, EventType.SESSION_START],
        timestamp__gte=now - timedelta(days=_INACTIVITY_DAYS), user__isnull=False,
    )
    return User.objects.filter(
        is_active=True, profile__receive_encouragement_push_notifications=True,
    ).exclude(pk__in=recent.values('user_id'))


@shared_task
def send_inactive_fast_member_nudge_task():
    now = timezone.now()
    for day, users in audience('encouragement', now, window='nudge_inactive').items():
        for fast in Fast.objects.filter(days__date=day).distinct():
            inactive = _inactive_users(now).filter(pk__in=users, profile__fasts=fast)
            queue_encouragement(
                'nudge_inactive', inactive.values_list('pk', flat=True), now,
                INACTIVE_FAST_MEMBER_MESSAGE.replace('{fast_name}', str(fast.name), 1), f'fast/{fast.id}',
            )


@shared_task
def send_activity_feed_nudge_task():
    now = timezone.now()
    groups = audience('encouragement', now, window='nudge_activity_feed')
    users = _inactive_users(now).filter(pk__in=[uid for group in groups.values() for uid in group]).annotate(
        unread_count=Count('activity_feed_items', filter=Q(activity_feed_items__is_read=False)),
    ).filter(unread_count__gte=5)
    counts = dict(users.values_list('pk', 'unread_count'))
    claims = claim_encouragement('nudge_activity_feed', counts, now)
    with release_on_failure(claims.values()):
        for count, group in claimed_groups(claims, counts):
            send_push_notification_task.delay(
                message=ACTIVITY_FEED_NUDGE_MESSAGE.format(count=count), data={'screen': 'activity'},
                user_ids=list(group), claim_ids=_claim_ids(group),
                notification_type='encouragement', **telemetry_task_kwargs('nudge_activity_feed'),
            )


@shared_task
def send_prayer_acceptance_nudge_task():
    from prayers.models import PrayerRequest, PrayerRequestAcceptance, PrayerRequestPrayerLog
    from django.db.models import Exists, OuterRef

    now = timezone.now()
    window = timedelta(days=2)
    # Prayer logs are stored as UTC dates. Acceptance timestamps are instants.
    recent = PrayerRequestPrayerLog.objects.filter(
        prayer_request=OuterRef('prayer_request'), user=OuterRef('user'), prayed_on_date__gte=now.date() - window,
    )
    for day, users in audience('prayer_nudge', now).items():
        overdue = PrayerRequestAcceptance.objects.filter(
            prayer_request__in=PrayerRequest.objects.get_active_approved(), counts_for_milestones=True,
            user_id__in=users,
        ).filter(~Exists(recent))
        by_user = defaultdict(list)
        for uid, rid, accepted in overdue.values_list('user_id', 'prayer_request_id', 'accepted_at'):
            if accepted.astimezone(users[uid]).date() <= day - window:
                by_user[uid].append(rid)
        claims = claim_day('prayer_nudge', day, by_user, now)
        keys = {
            uid: (len(ids), f'prayer-request/{ids[0]}' if len(ids) == 1 else 'prayer-requests')
            for uid, ids in by_user.items()
        }
        with release_on_failure(claims.values()):
            for (count, screen), group in claimed_groups(claims, keys):
                message = PRAYER_NUDGE_SINGLE_MESSAGE if count == 1 else PRAYER_NUDGE_MULTIPLE_MESSAGE.format(count=count)
                send_push_notification_task.delay(
                    message=message, data={'screen': screen}, user_ids=list(group), claim_ids=_claim_ids(group),
                    notification_type='prayer_nudge', **telemetry_task_kwargs('nudge_prayer_acceptance'),
                )


def flush_prayer_updates(occasion=None):
    for key, ids in ready_updates(occasion).items():
        try:
            send_prayer_update_task.delay(occasion=key, user_ids=ids)
        except Exception:
            logger.exception('Failed to queue prayer update')


@shared_task
def send_prayer_update_task(occasion, user_ids):
    from .constants import PRAYER_REQUEST_THANKS_MESSAGE, PRAYER_REQUEST_COMPLETED_MESSAGE

    from prayers.models import PrayerRequest
    from .delivery import cancel_prayer_updates

    kind, request_id, _ = occasion.split(':')
    if not PrayerRequest.objects.filter(pk=request_id).exclude(status='deleted').exists():
        cancel_prayer_updates(request_id)
        return
    data = {'screen': f'prayer-request/{request_id}'}
    for start in range(0, len(user_ids), 100):
        pending = PushDelivery.objects.filter(occasion=occasion, user_id__in=user_ids[start:start + 100], pending=True)
        ids = list(pending.filter(
            user__is_active=True, user__profile__receive_prayer_updates_push_notifications=True,
            user__device_tokens__is_active=True,
        ).values_list('user_id', flat=True).distinct())
        # No active device or consent. Do not retry these on every maintenance pass.
        pending.exclude(user_id__in=ids).update(pending=False)
        if not ids:
            continue
        claims = dict(pending.filter(user_id__in=ids).values_list('user_id', 'pk'))
        if kind == 'prayer_thanks':
            data['prayer_request_id'] = int(request_id)
            send_push_notification(
                message=PRAYER_REQUEST_THANKS_MESSAGE, data=data, users=ids, claims=claims,
                notification_type='prayer_updates', **telemetry_task_kwargs('prayer_thanks'),
            )
        else:
            send_push_notification(
                message=PRAYER_REQUEST_COMPLETED_MESSAGE, data=data, users=ids, claims=claims,
                notification_type='prayer_updates', **telemetry_task_kwargs('prayer_request_completed'),
            )


@shared_task
def maintain_push_deliveries_task():
    PushDelivery.objects.filter(created_at__lt=timezone.now() - timedelta(days=31)).delete()
    flush_prayer_updates()


@shared_task(soft_time_limit=210, time_limit=240)
def collect_push_receipts_task():
    from .receipts import collect_receipts

    collect_receipts()
