import logging
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, soft_time_limit=180, time_limit=210, acks_late=True)
def screen_resume_task(self, resume_id: int):
    from apps.core.models import Resume
    from apps.core.services.resume_service import ResumeService

    try:
        resume = Resume.objects.select_related('job').get(id=resume_id)
        logger.info(f"Starting screening for resume {resume_id}")

        result = ResumeService.process_resume(resume)

        if result.get('success'):
            logger.info(f"Completed screening for resume {resume_id}: Score={result.get('final_score')}, Tier={result.get('tier')}")
        else:
            logger.error(f"Screening failed for resume {resume_id}: {result.get('error')}")
        return result

    except SoftTimeLimitExceeded:
        logger.error(f"Resume {resume_id} screening timed out after 180s")
        try:
            Resume.objects.filter(id=resume_id).update(
                screening_status='failed',
                reasoning='Screening timed out — the AI took too long to respond. Re-run to try again.',
            )
        except Exception as update_err:
            logger.warning(f"Could not update status after timeout for resume {resume_id}: {update_err}")
        return {'error': 'timeout', 'resume_id': resume_id}

    except Resume.DoesNotExist:
        logger.error(f"Resume {resume_id} not found — may have been deleted")
        # all_objects reaches soft-deleted rows to prevent them staying 'processing'
        Resume.all_objects.filter(id=resume_id).update(screening_status='failed')
        return {'error': 'Resume not found'}

    except Exception as e:
        logger.exception(f"Error screening resume {resume_id}: {e}")

        retries_left = self.max_retries - self.request.retries
        if retries_left > 0:
            # Keep as pending so UI shows it queued, not failed, while retrying
            try:
                Resume.objects.filter(id=resume_id).update(screening_status='pending', updated_at=timezone.now())
            except Exception as update_err:
                logger.warning(f"Could not reset status to pending for resume {resume_id}: {update_err}")
        else:
            try:
                Resume.objects.filter(id=resume_id).update(
                    screening_status='failed',
                    reasoning=f'Screening failed repeatedly — {e}. Re-run to try again.',
                )
            except Exception as update_err:
                logger.warning(f"Could not update status to failed for resume {resume_id}: {update_err}")
            logger.error(f"Resume {resume_id} permanently failed after {self.max_retries} retries")

        raise self.retry(exc=e, countdown=60)


@shared_task(bind=True, max_retries=2, soft_time_limit=180, time_limit=210, acks_late=True)
def verify_resume_links_task(self, resume_id: int):
    from apps.core.models import Resume
    from apps.core.services.link_verifier import LinkVerifier

    try:
        resume = Resume.objects.get(id=resume_id)
    except Resume.DoesNotExist:
        logger.warning(
            "Resume %s not found for link verification — skipping (deleted or invalid id)",
            resume_id,
        )
        Resume.all_objects.filter(id=resume_id).update(verification_status='failed')
        return {'error': 'Resume not found'}

    try:
        resume.verification_status = 'processing'
        resume.save(update_fields=['verification_status', 'updated_at'])

        result = LinkVerifier.verify_resume(resume)

        status = result.get('status', 'completed')
        if status == 'skipped':
            resume.verification_status = 'skipped'
        elif status == 'failed':
            resume.verification_status = 'failed'
        else:
            resume.verification_status = status

        resume.verification_results = result
        resume.verification_score = result.get('verification_score')

        from django.utils import timezone
        resume.verified_at = timezone.now() if resume.verification_status == 'completed' else None

        resume.save(update_fields=[
            'verification_results', 'verification_score',
            'verification_status', 'verified_at', 'updated_at'
        ])

        return result

    except SoftTimeLimitExceeded:
        logger.error(f"Link verification timed out for resume {resume_id}")
        Resume.objects.filter(id=resume_id).update(verification_status='failed', verified_at=None)
        return {'error': 'timeout'}
    except Exception as e:
        logger.exception(f"Link verification failed for resume {resume_id}: {e}")
        try:
            Resume.objects.filter(id=resume_id).update(verification_status='failed', verified_at=None)
        except Exception as update_err:
            logger.warning(f"Could not update verification status: {update_err}")
        raise self.retry(exc=e, countdown=30)


@shared_task
def batch_screen_resumes(job_id: int):
    from django.utils import timezone
    from apps.core.models import Resume

    # skip_locked=True prevents concurrent calls from dispatching the same resumes twice
    with transaction.atomic():
        resume_ids = list(
            Resume.objects.select_for_update(skip_locked=True).filter(
                job_id=job_id,
                screening_status='pending',
                is_deleted=False,
            ).values_list('id', flat=True)[:500]
        )

        if not resume_ids:
            return {'queued': 0}

        Resume.objects.filter(id__in=resume_ids).update(
            screening_status='processing', updated_at=timezone.now())

    from apps.core.services.screening_queue import queue_screening
    for resume_id in resume_ids:
        queue_screening(resume_id)

    return {'queued': len(resume_ids)}


@shared_task(ignore_result=True)
def release_stale_screenings():
    """Fail résumés whose screening task was lost, so they show up for a re-run.

    A row saved as 'processing' whose message never reached a worker (broker
    down, worker killed) would otherwise sit in 'processing' for ever, and
    neither the candidate nor the recruiter could get it screened.
    """
    from django.utils import timezone
    from apps.core.models import Resume
    from apps.core.services.screening_queue import (
        STALE_AFTER, STALE_HARD_AFTER, STALE_REASON, screening_backlog, stale_filter,
        stale_verification_filter)

    stale = stale_filter()
    backlog = screening_backlog()
    if backlog:
        logger.info('screening.stale_sweep_deferred backlog=%s', backlog)
        stale &= stale_filter(timezone.now() - STALE_HARD_AFTER + STALE_AFTER)
    count = Resume.objects.filter(stale).update(
        screening_status='failed', reasoning=STALE_REASON, updated_at=timezone.now())
    if count:
        logger.warning('screening.released_stale count=%s', count)
    # A lost link check would otherwise keep the row polling for ever.
    links = Resume.objects.filter(stale_verification_filter()).update(
        verification_status='failed', verified_at=None, updated_at=timezone.now())
    if links:
        logger.warning('verification.released_stale count=%s', links)
    return {'released': count, 'links_released': links}


@shared_task(ignore_result=True)
def clear_expired_sessions():
    """Delete expired login and candidate sessions; Django never does this itself."""
    from django.core.management import call_command
    call_command('clearsessions')


@shared_task(ignore_result=True)
def close_expired_jobs():
    """Auto-close active jobs whose application deadline (closing_date) has passed.

    Mirrors the public apply guard (a job is "over" once today is *after* its
    closing_date), so listings and filters reflect reality without manual edits.
    Scheduled daily via Celery Beat (see config/celery.py).
    """
    from django.utils import timezone
    from apps.core.models import Job
    from apps.core.status import close_open_steps_for_job

    today = timezone.localdate()
    expired = list(Job.objects.filter(
        status='active',
        closing_date__isnull=False,
        closing_date__lt=today,
    ))
    now = timezone.now()
    for job in expired:
        job.status = 'closed'
        job.updated_at = now
        job.save(update_fields=['status', 'updated_at'])
        close_open_steps_for_job(job)

    if expired:
        logger.info("Auto-closed %d expired job(s) past their closing date", len(expired))
    return {'closed': len(expired)}


@shared_task(soft_time_limit=120, time_limit=150)
def draft_job_description_task(token: str, title: str, brief: str = '',
                               archetype: str = '') -> str:
    """Write one job description draft and leave it in the cache to be polled.

    Not done in the request: gunicorn is started with --timeout 30 while a
    reasoning-model call is allowed 60s, so a synchronous draft would have the
    web worker killed mid-generation and the recruiter shown nothing.
    """
    from apps.core.services import job_description

    try:
        text, used = job_description.generate(title, brief, archetype)
    except job_description.DraftError as exc:
        job_description.store_result(token, error=str(exc))
        return 'failed'
    except Exception:
        logger.exception('job_description.task_crashed token=%s', token)
        job_description.store_result(
            token, error='The draft could not be written just now. '
                         'Try again in a moment.')
        return 'failed'

    job_description.store_result(token, text=text, archetype=used)
    return 'done'


@shared_task(name='apps.core.tasks.send_rejection_email', soft_time_limit=60, time_limit=90)
def send_rejection_email(resume_id: int, user_id=None) -> str:
    """Email a rejected candidate once, and record who sent it and when.

    Not retried: a retry after an SMTP timeout could send the same letter twice.
    A failure is kept on the row and shown on the candidate page.
    """
    from django.core.cache import cache
    from apps.core.utils import claim_send

    # Two clicks far enough apart can queue two tasks; only one may send, and
    # the second then finds the first one's sent_at.
    if not claim_send('rejection-sending', resume_id, seconds=600):
        return 'in_progress'
    try:
        return _send_rejection_email(resume_id, user_id)
    finally:
        cache.delete(f'send-claim:rejection-sending:{resume_id}')


def _send_rejection_email(resume_id, user_id):
    from django.conf import settings
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string
    from django.utils import timezone
    from apps.core.models import Resume

    resume = Resume.objects.select_related('job').filter(pk=resume_id).first()
    if resume is None:
        return 'missing'
    if resume.rejection_email_sent_at:
        return 'already_sent'
    if resume.recruiter_status != 'rejected':
        Resume.all_objects.filter(pk=resume_id).update(
            rejection_email_error='Not sent: the candidate is no longer marked Rejected.')
        return 'not_rejected'

    context = {'candidate_name': ' '.join((resume.candidate_name or '').split()).title() or 'Candidate',
               'job_title': resume.job.title}
    message = EmailMultiAlternatives(
        subject=' '.join(f'Your application for {resume.job.title} at RecruitAI'.split()),
        body=render_to_string('core/email/rejection.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[resume.email],
        reply_to=[settings.CAREERS_REPLY_TO],
    )
    message.attach_alternative(render_to_string('core/email/rejection.html', context), 'text/html')
    try:
        message.send(fail_silently=False)
    except Exception as exc:
        Resume.all_objects.filter(pk=resume_id).update(rejection_email_error=str(exc)[:500])
        logger.exception('rejection_email.failed resume=%s', resume_id)
        return 'failed'
    Resume.all_objects.filter(pk=resume_id).update(
        rejection_email_sent_at=timezone.now(), rejection_email_sent_by_id=user_id,
        rejection_email_error='')
    logger.info('rejection_email.sent resume=%s by=%s', resume_id, user_id)
    return 'sent'


@shared_task(name='apps.core.tasks.send_application_received_email', soft_time_limit=60, time_limit=90)
def send_application_received_email(resume_id: int) -> str:
    """Thank a candidate who applied on the careers page, once.

    Not retried: a retry after an SMTP timeout could send the same letter twice.
    """
    from django.conf import settings
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string
    from apps.core.models import Resume
    from apps.core.utils import claim_send

    if not claim_send('application-received', resume_id, seconds=24 * 3600):
        return 'already_sent'
    resume = Resume.objects.select_related('job').filter(pk=resume_id).first()
    if resume is None:
        return 'missing'
    if not (resume.email or '').strip():
        return 'no_email'

    context = {'candidate_name': ' '.join((resume.candidate_name or '').split()).title() or 'Candidate',
               'job_title': resume.job.title}
    message = EmailMultiAlternatives(
        subject=' '.join(f'Thank you for applying for {resume.job.title} at RecruitAI'.split()),
        body=render_to_string('core/email/application_received.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[resume.email],
        reply_to=[settings.CAREERS_REPLY_TO],
    )
    message.attach_alternative(render_to_string('core/email/application_received.html', context), 'text/html')
    try:
        message.send(fail_silently=False)
    except Exception:
        logger.exception('application_received_email.failed resume=%s', resume_id)
        return 'failed'
    logger.info('application_received_email.sent resume=%s', resume_id)
    return 'sent'


@shared_task(bind=True, max_retries=2, soft_time_limit=120, time_limit=150, acks_late=True)
def find_talent_matches_task(self, job_id: int):
    from apps.core.models import Job, TalentMatch
    from apps.core.services import talent_match
    from apps.core.services.ai_screener import JobTypeDetectionError, detect_job_type_with_reason
    from apps.core.utils import queue_task

    job = Job.objects.filter(pk=job_id).first()
    if job is None or not job.description or not talent_match.has_work(job):
        return {'queued': 0}
    try:
        job_type, reason = detect_job_type_with_reason(job.description)
    except JobTypeDetectionError as exc:
        raise self.retry(exc=exc, countdown=60)
    ids = [m.pk for m in talent_match.find_matches(job)]
    if not job_type:
        TalentMatch.objects.filter(pk__in=ids).update(
            status=TalentMatch.FAILED, error=(reason or 'The job family could not be detected.')[:300],
            updated_at=timezone.now())
        return {'queued': 0}
    unqueued = [pk for pk in ids if not queue_task(screen_talent_match_task, pk, job_type)]
    TalentMatch.objects.filter(pk__in=unqueued).update(
        status=TalentMatch.FAILED, error='The background queue was unavailable. Refresh to try again.',
        updated_at=timezone.now())
    return {'queued': len(ids) - len(unqueued)}


@shared_task(bind=True, max_retries=2, soft_time_limit=180, time_limit=210, acks_late=True)
def screen_talent_match_task(self, match_id: int, job_type: str = ''):
    from apps.core.models import TalentMatch
    from apps.core.services import talent_match
    from apps.core.services.ai_screener import screen_resume

    match = TalentMatch.objects.select_related('job', 'resume').filter(pk=match_id).first()
    if match is None or match.added_resume_id or match.status == TalentMatch.COMPLETED:
        return {'skipped': match_id}
    if match.resume.is_deleted or match.job.is_deleted:
        talent_match.record_result(match, {'error': 'The application was deleted.'})
        return {'skipped': match_id}
    TalentMatch.objects.filter(pk=match_id).update(status=TalentMatch.PROCESSING, updated_at=timezone.now())
    try:
        result = screen_resume(match.resume.raw_text, match.job.description,
                               resume_id=match.resume_id, job_type=job_type)
    except SoftTimeLimitExceeded:
        talent_match.record_result(match, {'error': 'Matching timed out. Refresh to try again.'})
        return {'error': 'timeout'}
    except Exception as exc:
        if self.request.retries < self.max_retries:
            TalentMatch.objects.filter(pk=match_id).update(status=TalentMatch.PENDING, updated_at=timezone.now())
            raise self.retry(exc=exc, countdown=60)
        logger.exception('talent_match.failed match=%s', match_id)
        talent_match.record_result(match, {'error': f'Matching failed: {exc}'})
        return {'error': str(exc)}
    talent_match.record_result(match, result)
    return {'match': match_id, 'status': match.status, 'score': match.final_score}


STATUS_EMAIL_MESSAGES = {
    'shortlisted': (
        'Application Update',
        'Your application has been shortlisted for further review.',
    ),
    'phone_screen': (
        'Phone Screening',
        "We'd like to schedule a phone screening with you. Please check your portal for details.",
    ),
    'interviewing': (
        'Interview Invitation',
        "You've been invited for an interview. Please check your portal for scheduling details.",
    ),
    'selected': (
        'Congratulations!',
        "Congratulations! You've been selected. Please check your portal for the next steps.",
    ),
    'info_received': (
        'Information Received',
        "We've received your information. Thank you for completing your submission.",
    ),
    'bgv_completed': (
        'Verification Complete',
        'Your background verification is complete. Please check your portal for an update.',
    ),
    'offer_extended': (
        'Offer Letter',
        'An offer letter is waiting for your review. Please log in to your portal to respond.',
    ),
    'pre_onboarding': (
        'Pre-Onboarding',
        'Your onboarding process has begun. Please check your portal for the next steps.',
    ),
    'hired': (
        'Welcome to the Team!',
        'Welcome aboard! Your onboarding is now complete.',
    ),
}

SKIP_STATUS_EMAIL = frozenset({'new', 'rejected', 'withdrawn', 'assessment'})


@shared_task(name='apps.core.tasks.send_status_update_email', ignore_result=True,
             soft_time_limit=60, time_limit=90)
def send_status_update_email(resume_id: int, to_status: str) -> str:
    from django.conf import settings
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string
    from django.urls import reverse
    from apps.core.links import absolute_url
    from apps.core.models import Resume
    from apps.core.utils import claim_send

    if to_status in SKIP_STATUS_EMAIL:
        return 'skipped'

    claim_key = f'status-update-{to_status}'
    if not claim_send(claim_key, resume_id, seconds=3600):
        return 'already_sent'

    resume = Resume.objects.select_related('job').filter(pk=resume_id).first()
    if resume is None:
        return 'missing'
    if not (resume.email or '').strip():
        return 'no_email'

    heading, message = STATUS_EMAIL_MESSAGES.get(
        to_status, ('Application Update', 'There is an update on your application.'))

    candidate_name = ' '.join((resume.candidate_name or '').split()).title() or 'Candidate'
    portal_url = absolute_url(reverse('candidate_portal:dashboard'))

    context = {
        'candidate_name': candidate_name,
        'job_title': resume.job.title,
        'heading': heading,
        'message': message,
        'portal_url': portal_url,
        'to_status': to_status,
    }

    subject = f'{heading} — {resume.job.title} at RecruitAI'

    email = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string('core/email/status_update.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[resume.email],
        reply_to=[settings.CAREERS_REPLY_TO],
    )
    email.attach_alternative(
        render_to_string('core/email/status_update.html', context), 'text/html')
    try:
        email.send(fail_silently=False)
    except Exception:
        logger.exception('status_update_email.failed resume=%s status=%s', resume_id, to_status)
        return 'failed'
    logger.info('status_update_email.sent resume=%s status=%s', resume_id, to_status)
    return 'sent'


@shared_task(ignore_result=True, soft_time_limit=30, time_limit=45)
def fire_webhooks(event: str, payload: dict):
    import hashlib
    import hmac
    import json
    import requests
    from apps.core.models import Webhook

    hooks = Webhook.objects.filter(is_active=True)
    for hook in hooks:
        if event not in (hook.events or []):
            continue
        body = json.dumps(payload, default=str)
        headers = {'Content-Type': 'application/json'}
        if hook.secret:
            sig = hmac.new(hook.secret.encode(), body.encode(), hashlib.sha256).hexdigest()
            headers['X-Webhook-Signature'] = sig
        try:
            resp = requests.post(hook.url, data=body, headers=headers, timeout=10)
            logger.info('webhook.delivered hook=%s event=%s status=%s', hook.pk, event, resp.status_code)
        except Exception:
            logger.exception('webhook.failed hook=%s event=%s', hook.pk, event)
