"""Moving a candidate through the recruiter statuses, by hand or automatically.

Every change goes through here so that three things always happen together:
the rules are checked, the change is recorded in the history, and whatever a
status sends (the assessment link, the information form) goes out once.
"""
import logging
import threading

from django.db import transaction
from django.db.models import Q as models_Q
from django.utils import timezone

from .models import Resume, StatusChange

logger = logging.getLogger(__name__)

OUTCOMES_THE_SYSTEM_NEVER_MOVES = frozenset({'rejected', 'withdrawn', 'hired'})

# From Selected on, the candidate is being hired: HR verification, reference
# checks and candidate mapping open, and the information form is sent.
POST_SELECTION = frozenset({
    'selected', 'info_received', 'bgv_completed', 'offer_extended', 'pre_onboarding', 'hired',
})
# Statuses in which the information form may be sent or resent: it collects
# NID and family details, so never before Selected, and not once Onboarded.
INFORMATION_FORM_OPEN = POST_SELECTION - {'hired'}
# Statuses in which the assessment link may be (re)sent by HR.
ASSESSMENT_OPEN = frozenset({
    'assessment', 'interviewing', 'selected', 'info_received', 'bgv_completed',
    'offer_extended', 'pre_onboarding',
})


class StatusError(Exception):
    """The change is not allowed; the message is shown to the recruiter."""


def rank(status: str) -> int:
    """Position in the pipeline; -1 for Rejected / Withdrawn."""
    try:
        return Resume.PIPELINE_ORDER.index(status or 'new')
    except ValueError:
        return -1


def change_status(resume, new_status, *, user=None, source=StatusChange.MANUAL, reason='',
                   notify_candidate=True):
    """Set the status, record it, and run what the new status sends.

    Returns a list of (level, text) notes for the recruiter. Raises StatusError
    when a rule forbids the change.
    """
    valid = {key for key, _ in Resume.RECRUITER_STATUS_CHOICES}
    if new_status not in valid:
        raise StatusError('Invalid status.')

    with transaction.atomic():
        # Locked so a manual change and an automatic one cannot both read the
        # old status and the later write silently undo the earlier one.
        locked = Resume.all_objects.select_for_update().get(pk=resume.pk)
        previous = locked.recruiter_status or 'new'
        resume.recruiter_status = previous
        resume.onboarding_checklist = locked.onboarding_checklist
        if source == StatusChange.AUTO and (
                previous in OUTCOMES_THE_SYSTEM_NEVER_MOVES or rank(new_status) <= rank(previous)):
            raise StatusError('The candidate has already moved on.')
        if new_status == 'hired' and new_status != previous and not resume.onboarding_complete:
            remaining = len(Resume.ONBOARDING_CHECKLIST) - resume.onboarding_done_count
            raise StatusError(
                f'Complete the Pre-Onboarding checklist first — {remaining} item'
                f'{"s" if remaining != 1 else ""} still open. A candidate can only be marked '
                'Onboarded once every item is done.')
        if previous == new_status:
            return []
        resume.recruiter_status = new_status
        resume.save(update_fields=['recruiter_status', 'updated_at'])
        StatusChange.objects.create(
            resume=resume, from_status=previous, to_status=new_status,
            changed_by=user, source=source, reason=reason[:200])
    logger.info('status.changed resume=%s %s->%s source=%s by=%s',
                resume.pk, previous, new_status, source, getattr(user, 'pk', None))
    from apps.core.activity import log_activity
    status_label = dict(Resume.RECRUITER_STATUS_CHOICES).get(new_status, new_status)
    log_activity(
        'status_change',
        f'{resume.candidate_name} moved to {status_label}',
        actor=user, resume=resume,
        metadata={'from': previous, 'to': new_status},
    )
    from apps.core.utils import queue_task
    if notify_candidate:
        from apps.core.tasks import send_status_update_email
        queue_task(send_status_update_email, resume.pk, new_status)
    from apps.core.tasks import fire_webhooks
    queue_task(fire_webhooks, 'status_change', {
        'resume_id': resume.pk,
        'job_id': resume.job_id,
        'candidate_name': resume.candidate_name,
        'from_status': previous,
        'to_status': new_status,
    })
    notes = _run_entry_actions(resume, previous, new_status, user)
    _run_workflow_rules(resume, new_status, user)
    return notes


def advance(resume, target, *, reason, user=None) -> bool:
    """Move forward automatically, never backwards and never out of an outcome."""
    if target in OUTCOMES_THE_SYSTEM_NEVER_MOVES:
        return False
    try:
        return bool(change_status(resume, target, user=user, source=StatusChange.AUTO, reason=reason)
                    or resume.recruiter_status == target)
    except StatusError:
        return False


def _run_entry_actions(resume, previous, new_status, user):
    from apps.core.services.verification_gate import after_status_change
    after_status_change(resume)
    notes = []
    if new_status in ('rejected', 'withdrawn'):
        notes += _close_open_steps(resume)
    if new_status == 'assessment':
        notes += _send_assessments(resume, user)
    # The information form goes out when the candidate first reaches Selected,
    # also when a recruiter jumps straight past it.
    if rank(previous) < rank('selected') <= rank(new_status) and new_status in POST_SELECTION:
        notes += _send_information_form(resume, user)
    return notes


def _send_assessments(resume, user):
    from apps.sei_assessment import instruments
    from apps.sei_assessment.services import InviteError, issue_invite
    if not instruments.clean_keys(resume.job.assessments):
        return [('info', f'{resume.job.title} does not ask for an assessment, so nothing was sent.')]
    try:
        invitation = issue_invite(resume, user=user)
    except InviteError as exc:
        logger.warning('sei.invite_skipped resume=%s reason=%s', resume.pk, exc)
        return [('error', f'Assessment not sent: {exc}')]
    if not getattr(invitation, 'queued', True):
        until = timezone.localtime(invitation.token_expires_at).strftime('%-d %b, %-I:%M %p')
        return [('info', f'The assessment link was already sent and works until {until}; it was not sent again.')]
    return [('success', f'Assessment link sent to {resume.email}.')]


def _send_information_form(resume, user):
    from apps.employee_form.services import InviteError, issue_invite
    existing = getattr(resume, 'employee_form', None)
    # Emailed and still open. A link closed when the candidate was rejected is
    # sent again (with a fresh window) if they come back.
    already = bool(getattr(existing, 'invited_at', None)) and not existing.is_expired
    try:
        # A form row whose first email never left (queue down at the time) is
        # sent now; one already emailed is left alone.
        issue_invite(resume, user=user, resend=existing is not None and not already)
    except InviteError as exc:
        logger.warning('employee_form.invite_skipped resume=%s reason=%s', resume.pk, exc)
        return [('error', str(exc))]
    if already:
        return [('info', 'The information form was already sent earlier; it was not sent again.')]
    return [('success', f'Information form sent to {resume.email}.')]


def _close_open_steps(resume):
    """A candidate who is out of the process stops receiving anything.

    Scheduled interviews are cancelled (everyone invited is told), and every
    unfinished link -- information form, assessment, referee requests -- is
    closed with its session, so no more personal data or references are
    collected. Moving the candidate back later and resending reopens them.
    """
    from django.utils import timezone
    from apps.employee_form.models import EmployeeForm
    from apps.interviews.models import Interview
    from apps.interviews.views import _queue_cancellation
    from apps.reference_checks.models import ReferenceCheck
    from apps.sei_assessment.models import AssessmentInvitation

    now = timezone.now()
    today = timezone.localdate()
    notes = []
    all_scheduled = list(Interview.objects.filter(resume=resume, status=Interview.SCHEDULED))
    future = [iv for iv in all_scheduled if iv.scheduled_date >= today]
    past = [iv for iv in all_scheduled if iv.scheduled_date < today]
    for interview in future:
        Interview.objects.filter(pk=interview.pk).update(status=Interview.CANCELLED)
        interview.status = Interview.CANCELLED
        _queue_cancellation(interview)
    if past:
        Interview.objects.filter(pk__in=[iv.pk for iv in past]).update(status=Interview.COMPLETED)
    if future:
        notes.append(('info', f'{len(future)} upcoming interview{"s" if len(future) != 1 else ""} '
                              'cancelled; everyone invited is being told.'))
    if past:
        notes.append(('info', f'{len(past)} past interview{"s" if len(past) != 1 else ""} '
                              'marked completed.'))
    closed = 0
    closed += EmployeeForm.objects.filter(resume=resume, is_submitted=False).update(
        token_expires_at=now, otp_verified_at=None)
    closed += AssessmentInvitation.objects.filter(resume=resume).update(token_expires_at=now, otp_verified_at=None)
    closed += ReferenceCheck.objects.filter(resume=resume, is_submitted=False).update(
        token_expires_at=now, otp_verified_at=None)
    if closed:
        notes.append(('info', 'Open form, assessment and referee links were closed.'))
    logger.info('status.closed_open_steps resume=%s interviews=%s links=%s', resume.pk, len(all_scheduled), closed)
    return notes


def close_open_steps_for_job(job):
    from django.utils import timezone
    from apps.core.models import Resume
    from apps.employee_form.models import EmployeeForm
    from apps.interviews.models import Interview
    from apps.reference_checks.models import ReferenceCheck
    from apps.sei_assessment.models import AssessmentInvitation

    for resume in Resume.objects.filter(job=job, interviews__status=Interview.SCHEDULED).distinct():
        _close_open_steps(resume)
    now = timezone.now()
    closed = EmployeeForm.objects.filter(resume__job=job, is_submitted=False).update(
        token_expires_at=now, otp_verified_at=None)
    closed += AssessmentInvitation.objects.filter(resume__job=job).update(token_expires_at=now, otp_verified_at=None)
    closed += ReferenceCheck.objects.filter(resume__job=job, is_submitted=False).update(
        token_expires_at=now, otp_verified_at=None)
    logger.info('status.closed_open_steps_for_job job=%s links=%s', job.pk, closed)


_workflow_depth = threading.local()

def _run_workflow_rules(resume, new_status, user):
    depth = getattr(_workflow_depth, 'value', 0)
    if depth >= 3:
        logger.warning('workflow.max_depth resume=%s status=%s', resume.pk, new_status)
        return
    _workflow_depth.value = depth + 1
    try:
        _do_run_workflow_rules(resume, new_status, user)
    finally:
        _workflow_depth.value = depth


def _do_run_workflow_rules(resume, new_status, user):
    from .models import WorkflowRule, ResumeNote
    rules = WorkflowRule.objects.filter(
        is_active=True, trigger='status_enter', trigger_value=new_status
    ).filter(models_Q(job=resume.job) | models_Q(job__isnull=True))
    for rule in rules:
        try:
            if rule.action == 'add_note' and rule.action_value:
                ResumeNote.objects.create(
                    resume=resume, text=f'[Auto] {rule.action_value}')
            elif rule.action == 'send_email':
                from apps.core.tasks import send_status_update_email
                from apps.core.utils import queue_task
                queue_task(send_status_update_email, resume.pk, new_status)
            elif rule.action == 'set_status' and rule.action_value:
                change_status(resume, rule.action_value, user=user,
                              source=StatusChange.AUTO, reason=f'Workflow: {rule.name}')
        except Exception:
            logger.exception('workflow.rule_failed rule=%s resume=%s', rule.pk, resume.pk)

