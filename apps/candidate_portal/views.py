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
from django_ratelimit.decorators import ratelimit

from apps.core.models import Job, Resume
from apps.core.utils import compute_file_hash
from .models import CandidateProfile, PortalSession

logger = logging.getLogger(__name__)

PORTAL_SESSION_KEY = '_portal_session'
PORTAL_NEXT_KEY = '_portal_next'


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
        subject='Your verification code — SSL Wireless Careers',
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


def _build_pending_actions(resume):
    pending_actions = []
    if hasattr(resume, 'assessment_invitation'):
        inv = resume.assessment_invitation
        if not inv.is_complete and inv.otp_verified_at:
            pending_actions.append({
                'label': 'Complete Assessment',
                'url': f'/assessment/{inv.token}/',
            })
    if hasattr(resume, 'employeeform'):
        ef = resume.employeeform
        if not ef.is_submitted:
            pending_actions.append({
                'label': 'Complete Information Form',
                'url': f'/information-form/{ef.token}/',
            })
    return pending_actions


@ratelimit(key='ip', rate='10/m', method='POST', block=True)
def login_view(request):
    ps = _get_session(request)
    if ps:
        return redirect('candidate_portal:dashboard')

    next_url = request.GET.get('next', '')

    error = ''
    email = ''
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        next_url = request.POST.get('next', next_url)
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
                next_url = request.session.pop(PORTAL_NEXT_KEY, '')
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

    return render(request, 'candidate_portal/verify.html', {
        'email': ps.email,
        'error': error,
        'is_locked': ps.otp_is_locked,
        'is_expired': ps.otp_is_expired,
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
            next_url = request.session.pop(PORTAL_NEXT_KEY, '')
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
        'error': error,
        'success': success,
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
        .select_related('job')
        .order_by('-created_at')
    )

    applied_job_ids = set(resumes.values_list('job_id', flat=True))

    applications = []
    for r in resumes:
        pipeline, status_info = _build_pipeline(r.recruiter_status)
        applications.append({
            'resume': r,
            'status_label': status_info.get('label', r.get_recruiter_status_display()),
            'pipeline': pipeline,
            'pending_actions': _build_pending_actions(r),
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

    return render(request, 'candidate_portal/dashboard.html', {
        'applications': applications,
        'open_jobs': open_jobs,
        'profile': profile,
        'email': ps.email,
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
            'job': job, 'closed': True, 'profile': profile,
        })

    already_applied = Resume.objects.filter(
        job=job, email__iexact=ps.email, is_deleted=False,
    ).exists()
    if already_applied:
        return render(request, 'candidate_portal/apply.html', {
            'job': job, 'already_applied': True, 'profile': profile,
        })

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
        'error': error,
    })


@_require_portal_auth
def application_detail_view(request, uuid):
    ps = request.portal_session
    profile = request.candidate_profile
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )

    pipeline, status_info = _build_pipeline(resume.recruiter_status)

    interviews = []
    for interview in resume.interviews.order_by('-scheduled_date', '-scheduled_time'):
        scheduled_at = None
        if interview.scheduled_date:
            scheduled_at = datetime.combine(
                interview.scheduled_date,
                interview.scheduled_time or datetime.min.time(),
            )
        interviews.append({
            'scheduled_at': scheduled_at,
            'location': interview.location,
            'notes': getattr(interview, 'candidate_notes', ''),
        })

    return render(request, 'candidate_portal/application_detail.html', {
        'resume': resume,
        'job': resume.job,
        'status_label': status_info.get('label', resume.get_recruiter_status_display()),
        'pipeline': pipeline,
        'pending_actions': _build_pending_actions(resume),
        'interviews': interviews,
        'is_terminal': resume.recruiter_status in ('hired', 'rejected', 'withdrawn'),
        'profile': profile,
    })


def logout_view(request):
    sk = request.session.pop(PORTAL_SESSION_KEY, None)
    if sk:
        PortalSession.objects.filter(session_key=sk).delete()
    return redirect('candidate_portal:login')
