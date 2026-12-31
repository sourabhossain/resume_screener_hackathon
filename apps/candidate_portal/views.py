import logging
import re
import secrets
from datetime import datetime

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.shortcuts import redirect, render, get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django_ratelimit.decorators import ratelimit

from apps.core.models import Job, Resume
from apps.core.utils import compute_file_hash
from .models import CandidateProfile, PortalSession

logger = logging.getLogger(__name__)

PORTAL_SESSION_KEY = '_portal_session'
PORTAL_NEXT_KEY = '_portal_next'


def _safe_next_url(url, request):
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return url
    return ''


def _get_session(request):
    sk = request.session.get(PORTAL_SESSION_KEY)
    if not sk:
        return None
    try:
        ps = PortalSession.objects.get(session_key=sk)
    except PortalSession.DoesNotExist:
        return None
    if not ps.is_valid:
        return None
    return ps


def _require_portal_auth(view):
    def wrapped(request, *args, **kwargs):
        ps = _get_session(request)
        if not ps:
            return redirect('candidate_portal:login')
        request.portal_session = ps
        request.candidate_profile, _ = CandidateProfile.objects.get_or_create(
            email=ps.email,
        )
        return view(request, *args, **kwargs)
    wrapped.__name__ = view.__name__
    wrapped.__module__ = view.__module__
    return wrapped


def _send_otp_email(email, otp):
    context = {'otp': otp, 'valid_minutes': PortalSession.OTP_VALIDITY_MINUTES}
    msg = EmailMultiAlternatives(
        subject='Your verification code — RecruitAI',
        body=render_to_string('candidate_portal/email/otp.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[email],
        reply_to=[getattr(settings, 'CAREERS_REPLY_TO', '')],
    )
    html = render_to_string('candidate_portal/email/otp.html', context)
    msg.attach_alternative(html, 'text/html')
    try:
        msg.send(fail_silently=False)
    except Exception:
        logger.exception('portal.otp_send_failed email=%s', email)
        return False
    return True


CANDIDATE_STATUSES = {
    'new': {'label': 'Application Received', 'step': 1},
    'shortlisted': {'label': 'Shortlisted', 'step': 2},
    'phone_screen': {'label': 'Phone Screening', 'step': 3},
    'assessment': {'label': 'Assessment', 'step': 4},
    'interviewing': {'label': 'Interviewing', 'step': 5},
    'selected': {'label': 'Selected', 'step': 6},
    'info_received': {'label': 'Information Received', 'step': 7},
    'bgv_completed': {'label': 'Verification Completed', 'step': 8},
    'offer_extended': {'label': 'Offer Extended', 'step': 9},
    'pre_onboarding': {'label': 'Pre-Onboarding', 'step': 10},
    'hired': {'label': 'Onboarded', 'step': 11},
    'rejected': {'label': 'Not Selected', 'step': -1},
    'withdrawn': {'label': 'Withdrawn', 'step': -2},
}

PIPELINE_STEPS = [
    ('new', 'Applied'),
    ('shortlisted', 'Shortlisted'),
    ('assessment', 'Assessment'),
    ('interviewing', 'Interview'),
    ('selected', 'Selected'),
    ('offer_extended', 'Offer'),
    ('hired', 'Onboarded'),
]


def _build_pipeline(recruiter_status):
    status_info = CANDIDATE_STATUSES.get(recruiter_status, {})
    step_num = status_info.get('step', 0)
    pipeline = []
    for key, label in PIPELINE_STEPS:
        s = CANDIDATE_STATUSES.get(key, {}).get('step', 0)
        if recruiter_status in ('rejected', 'withdrawn'):
            state = 'neutral'
        elif s < step_num:
            state = 'done'
        elif s == step_num:
            state = 'current'
        else:
            state = 'upcoming'
        pipeline.append({'key': key, 'label': label, 'state': state})
    return pipeline, status_info


def _build_tasks(resume):
    from django.urls import reverse
    tasks = []

    if hasattr(resume, 'employee_form'):
        ef = resume.employee_form
        if ef.is_submitted:
            tasks.append({
                'type': 'eif', 'label': 'Employee Information Form',
                'status': 'completed', 'status_label': 'Submitted',
                'detail': f'Submitted {ef.submitted_at.strftime("%b %d, %Y") if ef.submitted_at else ""}',
                'icon': 'clipboard-check', 'url': None,
            })
        elif ef.is_expired:
            tasks.append({
                'type': 'eif', 'label': 'Employee Information Form',
                'status': 'expired', 'status_label': 'Link Expired',
                'detail': 'Contact the recruiter for a new link.',
                'icon': 'clipboard', 'url': None,
            })
        else:
            step_num = ef.step_number
            total = ef.total_steps
            tasks.append({
                'type': 'eif', 'label': 'Employee Information Form',
                'status': 'action', 'status_label': f'Step {step_num} of {total}',
                'detail': 'Complete your personal and professional details.',
                'icon': 'clipboard',
                'url': reverse('candidate_portal:eif_entry', kwargs={'uuid': resume.uuid}),
                'progress': int((step_num - 1) / total * 100),
            })

    if hasattr(resume, 'assessment_invitation'):
        inv = resume.assessment_invitation
        sittings = inv.ordered_sittings()
        if not sittings:
            pass
        elif inv.is_complete:
            tasks.append({
                'type': 'assessment', 'label': 'Candidate Assessment',
                'status': 'completed', 'status_label': 'Completed',
                'detail': f'{len(sittings)} part(s) submitted.',
                'icon': 'academic-cap', 'url': None,
            })
        elif inv.is_expired:
            tasks.append({
                'type': 'assessment', 'label': 'Candidate Assessment',
                'status': 'expired', 'status_label': 'Expired',
                'detail': 'The assessment window has closed.',
                'icon': 'academic-cap', 'url': None,
            })
        else:
            done_count = sum(1 for s in sittings if s.is_submitted)
            total_count = len(sittings)
            if done_count > 0:
                sl = f'{done_count} of {total_count} parts done'
            else:
                sl = 'Ready to start'
            tasks.append({
                'type': 'assessment', 'label': 'Candidate Assessment',
                'status': 'action', 'status_label': sl,
                'detail': f'{total_count} part(s), timed.',
                'icon': 'academic-cap',
                'url': reverse('candidate_portal:assessment_entry', kwargs={'uuid': resume.uuid}),
                'progress': int(done_count / total_count * 100) if total_count else 0,
            })

    offers = list(resume.offer_letters.order_by('-created_at'))
    for offer in offers:
        from apps.offer_letters.models import OfferLetter
        if offer.status == OfferLetter.SENT:
            tasks.append({
                'type': 'offer', 'label': 'Offer Letter',
                'status': 'action', 'status_label': 'Review & Respond',
                'detail': f'{offer.position or resume.job.title}',
                'icon': 'document-text',
                'url': reverse('candidate_portal:offer_view', kwargs={'uuid': resume.uuid, 'pk': offer.pk}),
            })
        elif offer.status == OfferLetter.ACCEPTED:
            tasks.append({
                'type': 'offer', 'label': 'Offer Letter',
                'status': 'completed', 'status_label': 'Accepted',
                'detail': f'Accepted {offer.accepted_at.strftime("%b %d, %Y") if offer.accepted_at else ""}',
                'icon': 'document-text', 'url': None,
            })
        elif offer.status in (OfferLetter.DECLINED, OfferLetter.COUNTER):
            tasks.append({
                'type': 'offer', 'label': 'Offer Letter',
                'status': 'declined', 'status_label': offer.get_status_display(),
                'detail': '', 'icon': 'document-text', 'url': None,
            })

    interviews = list(resume.interviews.order_by('-scheduled_date', '-scheduled_time'))
    for interview in interviews:
        scheduled_at = None
        if interview.scheduled_date:
            scheduled_at = datetime.combine(
                interview.scheduled_date,
                interview.scheduled_time or datetime.min.time(),
            )
        needs_pick = (
            interview.self_schedule
            and interview.scheduling_token
            and interview.status == 'scheduled'
            and not interview.scheduling_slots.filter(is_selected=True).exists()
        )
        if needs_pick:
            tasks.append({
                'type': 'interview', 'label': 'Interview — Pick a Time',
                'status': 'action', 'status_label': 'Choose Slot',
                'detail': 'Select your preferred interview time.',
                'icon': 'video-camera',
                'url': reverse('interviews:self_schedule', kwargs={'token': interview.scheduling_token}),
                'external': True,
            })
        else:
            tasks.append({
                'type': 'interview', 'label': 'Interview',
                'status': 'info', 'status_label': interview.get_status_display() if hasattr(interview, 'get_status_display') else 'Scheduled',
                'detail': f'{scheduled_at.strftime("%b %d, %Y at %I:%M %p") if scheduled_at else "Date TBD"}'
                          f'{" · " + interview.location if interview.location else ""}',
                'icon': 'video-camera', 'url': None,
            })

    return tasks


def _build_pending_actions(resume):
    tasks = _build_tasks(resume)
    return [t for t in tasks if t.get('status') == 'action']


def _get_pending_count(email):
    resumes = Resume.objects.filter(
        email__iexact=email, is_deleted=False,
    ).select_related(
        'job', 'employee_form', 'assessment_invitation',
    ).prefetch_related('offer_letters', 'interviews', 'assessment_invitation__sittings')
    total = 0
    for r in resumes:
        total += len(_build_pending_actions(r))
    return total


@ratelimit(key='ip', rate='10/m', method='POST', block=True)
def login_view(request):
    ps = _get_session(request)
    if ps:
        next_url = _safe_next_url(request.GET.get('next', ''), request)
        return redirect(next_url or 'candidate_portal:dashboard')

    next_url = _safe_next_url(request.GET.get('next', ''), request)

    error = ''
    email = ''
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        next_url = _safe_next_url(request.POST.get('next', next_url), request)
        if not email or '@' not in email:
            error = 'Please enter a valid email address.'
        else:
            sk = secrets.token_hex(20)
            ps = PortalSession.objects.create(email=email, session_key=sk)
            otp = ps.issue_otp()
            ps.save()
            if _send_otp_email(email, otp):
                request.session[PORTAL_SESSION_KEY] = sk
                if next_url:
                    request.session[PORTAL_NEXT_KEY] = next_url
                return redirect('candidate_portal:verify')
            else:
                error = 'Could not send the verification code. Please try again.'

    return render(request, 'candidate_portal/login.html', {
        'error': error,
        'email': email,
        'next': next_url,
    })


@ratelimit(key='ip', rate='20/m', method='POST', block=True)
def verify_view(request):
    sk = request.session.get(PORTAL_SESSION_KEY)
    if not sk:
        return redirect('candidate_portal:login')
    try:
        ps = PortalSession.objects.get(session_key=sk)
    except PortalSession.DoesNotExist:
        return redirect('candidate_portal:login')

    if ps.is_valid:
        return redirect('candidate_portal:dashboard')

    error = ''
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'resend':
            otp = ps.issue_otp()
            ps.save()
            _send_otp_email(ps.email, otp)
            error = 'A new code has been sent to your email.'
        else:
            code = (request.POST.get('code') or '').strip()
            if ps.otp_is_locked:
                error = 'Too many attempts. Please request a new code.'
            elif ps.otp_is_expired:
                error = 'Code expired. Please request a new one.'
            elif ps.check_otp(code):
                request.session[PORTAL_SESSION_KEY] = sk
                CandidateProfile.objects.get_or_create(email=ps.email)
                next_url = _safe_next_url(request.session.pop(PORTAL_NEXT_KEY, ''), request)
                profile = CandidateProfile.objects.get(email=ps.email)
                if not profile.is_complete:
                    if next_url:
                        request.session[PORTAL_NEXT_KEY] = next_url
                    return redirect('candidate_portal:profile_setup')
                if next_url:
                    return redirect(next_url)
                return redirect('candidate_portal:dashboard')
            else:
                if ps.otp_is_locked:
                    error = 'Too many attempts. Please request a new code.'
                else:
                    error = f'Incorrect code. {ps.otp_attempts_left} attempt(s) left.'

    remaining = 0
    if ps.otp_expires_at:
        remaining = max(0, int((ps.otp_expires_at - timezone.now()).total_seconds()))

    return render(request, 'candidate_portal/verify.html', {
        'email': ps.email,
        'error': error,
        'is_locked': ps.otp_is_locked,
        'is_expired': ps.otp_is_expired,
        'remaining_seconds': remaining,
    })


@_require_portal_auth
def profile_setup_view(request):
    profile = request.candidate_profile
    if profile.is_complete and not request.GET.get('edit'):
        return redirect('candidate_portal:dashboard')

    error = ''
    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        phone = (request.POST.get('phone') or '').strip()
        if not name:
            error = 'Please enter your full name.'
        else:
            profile.name = name
            profile.phone = phone
            profile.save()
            next_url = _safe_next_url(request.session.pop(PORTAL_NEXT_KEY, ''), request)
            if next_url:
                return redirect(next_url)
            return redirect('candidate_portal:dashboard')

    return render(request, 'candidate_portal/profile_setup.html', {
        'profile': profile,
        'error': error,
    })


@_require_portal_auth
def profile_view(request):
    profile = request.candidate_profile

    error = ''
    success = False
    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        phone = (request.POST.get('phone') or '').strip()
        if not name:
            error = 'Please enter your full name.'
        else:
            profile.name = name
            profile.phone = phone
            profile.save()
            success = True

    return render(request, 'candidate_portal/profile.html', {
        'profile': profile,
        'email': request.portal_session.email,
        'error': error,
        'success': success,
        'total_pending': _get_pending_count(request.portal_session.email),
    })


@_require_portal_auth
def dashboard_view(request):
    ps = request.portal_session
    profile = request.candidate_profile

    if not profile.is_complete:
        return redirect('candidate_portal:profile_setup')

    resumes = (
        Resume.objects
        .filter(email__iexact=ps.email, is_deleted=False)
        .select_related('job', 'employee_form', 'assessment_invitation')
        .prefetch_related('offer_letters', 'interviews', 'assessment_invitation__sittings')
        .order_by('-created_at')
    )

    applied_job_ids = set(resumes.values_list('job_id', flat=True))

    applications = []
    total_pending = 0
    for r in resumes:
        pipeline, status_info = _build_pipeline(r.recruiter_status)
        pending = _build_pending_actions(r)
        total_pending += len(pending)
        applications.append({
            'resume': r,
            'status_label': status_info.get('label', r.get_recruiter_status_display()),
            'pipeline': pipeline,
            'pending_actions': pending,
            'is_terminal': r.recruiter_status in ('hired', 'rejected', 'withdrawn'),
        })

    from django.utils import timezone as tz
    open_jobs = list(
        Job.objects
        .filter(status='active')
        .filter(Q(closing_date__isnull=True) | Q(closing_date__gte=tz.localdate()))
        .exclude(pk__in=applied_job_ids)
        .order_by('-created_at')
    )

    hour = timezone.localtime().hour
    if hour < 12:
        greeting = 'Good morning'
    elif hour < 17:
        greeting = 'Good afternoon'
    else:
        greeting = 'Good evening'

    return render(request, 'candidate_portal/dashboard.html', {
        'applications': applications,
        'open_jobs': open_jobs,
        'profile': profile,
        'email': ps.email,
        'greeting': greeting,
        'total_pending': total_pending,
    })


@_require_portal_auth
def apply_view(request, slug):
    ps = request.portal_session
    profile = request.candidate_profile

    if not profile.is_complete:
        request.session[PORTAL_NEXT_KEY] = request.path
        return redirect('candidate_portal:profile_setup')

    job = get_object_or_404(Job, slug=slug, status='active')

    from django.utils import timezone as tz
    if job.closing_date and tz.localdate() > job.closing_date:
        return render(request, 'candidate_portal/apply.html', {
            'job': job, 'closed': True, 'profile': profile, 'email': ps.email,
            'total_pending': _get_pending_count(ps.email),
        })

    already_applied = Resume.objects.filter(
        job=job, email__iexact=ps.email, is_deleted=False,
    ).exists()
    if already_applied:
        return render(request, 'candidate_portal/apply.html', {
            'job': job, 'already_applied': True, 'profile': profile, 'email': ps.email,
            'total_pending': _get_pending_count(ps.email),
        })

    other_applications = list(
        Resume.objects.filter(email__iexact=ps.email, is_deleted=False)
        .exclude(job=job)
        .select_related('job')
        .values_list('job__title', flat=True)
    )

    error = ''
    if request.method == 'POST':
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            error = 'Please upload your resume (PDF or DOCX).'
        else:
            import os
            _, ext = os.path.splitext(uploaded_file.name)
            if ext.lower() not in ('.pdf', '.docx'):
                error = 'Only PDF and DOCX files are allowed.'
            elif uploaded_file.size > 5 * 1024 * 1024:
                error = 'File size must be under 5 MB.'
            else:
                file_hash = compute_file_hash(uploaded_file)
                from django.db import transaction
                with transaction.atomic():
                    Job.objects.select_for_update().filter(pk=job.pk).first()

                    if Resume.objects.filter(job=job, email__iexact=ps.email, is_deleted=False).exists():
                        error = 'You have already applied for this position.'
                    elif file_hash and Resume.objects.filter(job=job, file_hash=file_hash, is_deleted=False).exists():
                        error = 'This resume has already been submitted for this position.'
                    else:
                        resume = Resume(
                            job=job,
                            candidate_name=profile.name,
                            email=ps.email,
                            phone=profile.phone,
                            file=uploaded_file,
                            file_hash=file_hash,
                            source='careers',
                            source_detail='candidate_portal',
                            screening_status='processing',
                        )
                        resume.save()

                if not error:
                    from apps.core.services.screening_queue import queue_screening
                    queue_screening(resume.id)

                    from apps.core.tasks import send_application_received_email
                    from apps.core.utils import queue_task
                    transaction.on_commit(lambda: queue_task(send_application_received_email, resume.pk))

                    return redirect('candidate_portal:dashboard')

    return render(request, 'candidate_portal/apply.html', {
        'job': job,
        'profile': profile,
        'email': ps.email,
        'error': error,
        'other_applications': other_applications,
        'total_pending': _get_pending_count(ps.email),
    })


@_require_portal_auth
def application_detail_view(request, uuid):
    ps = request.portal_session
    profile = request.candidate_profile
    resume = get_object_or_404(
        Resume.objects
        .select_related('job', 'employee_form', 'assessment_invitation')
        .prefetch_related('interviews__scheduling_slots', 'interviews', 'offer_letters', 'status_changes'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )

    pipeline, status_info = _build_pipeline(resume.recruiter_status)
    tasks = _build_tasks(resume)
    has_actions = any(t['status'] == 'action' for t in tasks)

    status_labels = dict(Resume.RECRUITER_STATUS_CHOICES)
    history = sorted([
        {
            'label': status_labels.get(sc.to_status, sc.to_status),
            'date': sc.created_at,
            'from_label': status_labels.get(sc.from_status, sc.from_status) if sc.from_status else '',
        }
        for sc in resume.status_changes.all()
    ], key=lambda h: h['date'])

    return render(request, 'candidate_portal/application_detail.html', {
        'resume': resume,
        'job': resume.job,
        'status_label': status_info.get('label', resume.get_recruiter_status_display()),
        'pipeline': pipeline,
        'tasks': tasks,
        'has_actions': has_actions,
        'is_terminal': resume.recruiter_status in ('hired', 'rejected', 'withdrawn'),
        'history': history,
        'profile': profile,
        'email': ps.email,
        'total_pending': _get_pending_count(ps.email),
    })


@_require_portal_auth
def eif_entry_view(request, uuid):
    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )
    ef = getattr(resume, 'employee_form', None)
    if ef is None:
        return redirect('candidate_portal:application_detail', uuid=uuid)

    if ef.is_submitted or ef.is_expired:
        return redirect('candidate_portal:application_detail', uuid=uuid)

    if not ef.otp_verified_at:
        ef.otp_verified_at = timezone.now()
        ef.save(update_fields=['otp_verified_at'])

    request.session[f'employee_form_verified:{ef.token}'] = True
    ef.normalise_current_step()
    return redirect('employee_form:step', token=ef.token, step_key=ef.current_step)


@_require_portal_auth
def assessment_entry_view(request, uuid):
    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )
    inv = getattr(resume, 'assessment_invitation', None)
    if inv is None:
        return redirect('candidate_portal:application_detail', uuid=uuid)

    if inv.is_complete or inv.is_expired or not inv.ordered_sittings():
        return redirect('candidate_portal:application_detail', uuid=uuid)

    if not inv.otp_verified_at:
        inv.otp_verified_at = timezone.now()
        inv.save(update_fields=['otp_verified_at'])

    request.session[f'sei_verified:{inv.token}'] = True
    return redirect('sei_assessment:entry', token=inv.token)


@_require_portal_auth
def offer_view(request, uuid, pk):
    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )
    from apps.offer_letters.models import OfferLetter
    offer = get_object_or_404(OfferLetter, pk=pk, resume=resume)
    return redirect('offer_letters:respond', token=offer.token)


@_require_portal_auth
def withdraw_view(request, uuid):
    if request.method != 'POST':
        return redirect('candidate_portal:application_detail', uuid=uuid)

    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )

    if resume.recruiter_status in ('withdrawn', 'rejected', 'hired'):
        from django.contrib import messages
        messages.warning(request, 'This application cannot be withdrawn.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    from apps.core.status import StatusError, change_status
    reason = (request.POST.get('reason') or '').strip()[:200]
    try:
        change_status(resume, 'withdrawn', reason=reason or 'Candidate withdrew via portal')
    except StatusError:
        from django.contrib import messages
        messages.error(request, 'Could not withdraw. Please try again.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    from django.contrib import messages
    messages.success(request, f'Your application for {resume.job.title} has been withdrawn.')
    return redirect('candidate_portal:dashboard')


@_require_portal_auth
def update_resume_view(request, uuid):
    if request.method != 'POST':
        return redirect('candidate_portal:application_detail', uuid=uuid)

    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )

    if resume.recruiter_status in ('hired', 'rejected', 'withdrawn'):
        from django.contrib import messages
        messages.warning(request, 'This application can no longer be updated.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        from django.contrib import messages
        messages.error(request, 'No file uploaded.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    import os
    _, ext = os.path.splitext(uploaded_file.name)
    if ext.lower() not in ('.pdf', '.docx'):
        from django.contrib import messages
        messages.error(request, 'Only PDF and DOCX files are allowed.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    if uploaded_file.size > 5 * 1024 * 1024:
        from django.contrib import messages
        messages.error(request, 'File size must be under 5 MB.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    MAGIC = {'.pdf': b'%PDF', '.docx': b'PK\x03\x04'}
    uploaded_file.seek(0)
    header = uploaded_file.read(8)
    uploaded_file.seek(0)
    expected = MAGIC.get(ext.lower())
    if expected and not header.startswith(expected):
        from django.contrib import messages
        messages.error(request, 'File content does not match the expected format.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    from apps.core.services.malware_scan import scan_upload
    try:
        scan_upload(uploaded_file)
    except Exception:
        from django.contrib import messages
        messages.error(request, 'File failed security scan. Please try another file.')
        return redirect('candidate_portal:application_detail', uuid=uuid)

    resume.file = uploaded_file
    resume.file_hash = compute_file_hash(uploaded_file)
    resume.save(update_fields=['file', 'file_hash', 'updated_at'])

    if resume.screening_status in ('completed', 'failed'):
        resume.screening_status = 'pending'
        resume.save(update_fields=['screening_status', 'updated_at'])
        from apps.core.services.screening_queue import queue_screening
        queue_screening(resume.id)

    from django.contrib import messages
    messages.success(request, 'Your resume has been updated.')
    return redirect('candidate_portal:application_detail', uuid=uuid)


def logout_view(request):
    sk = request.session.pop(PORTAL_SESSION_KEY, None)
    if sk:
        PortalSession.objects.filter(session_key=sk).delete()
    return redirect('candidate_portal:login')
