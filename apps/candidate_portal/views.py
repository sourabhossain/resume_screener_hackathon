import logging
import secrets

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.shortcuts import redirect, render, get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django_ratelimit.decorators import ratelimit

from apps.core.models import Resume
from .models import PortalSession

logger = logging.getLogger(__name__)

PORTAL_SESSION_KEY = '_portal_session'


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


@ratelimit(key='ip', rate='10/m', method='POST', block=True)
def login_view(request):
    ps = _get_session(request)
    if ps:
        return redirect('candidate_portal:dashboard')

    error = ''
    email = ''
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        if not email or '@' not in email:
            error = 'Please enter a valid email address.'
        else:
            has_applications = Resume.objects.filter(email__iexact=email, is_deleted=False).exists()
            if not has_applications:
                error = 'No applications found for this email. Please apply for a position first.'
            else:
                sk = secrets.token_hex(20)
                ps = PortalSession.objects.create(email=email, session_key=sk)
                otp = ps.issue_otp()
                ps.save()
                if _send_otp_email(email, otp):
                    request.session[PORTAL_SESSION_KEY] = sk
                    return redirect('candidate_portal:verify')
                else:
                    error = 'Could not send the verification code. Please try again.'

    return render(request, 'candidate_portal/login.html', {
        'error': error,
        'email': email,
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
def dashboard_view(request):
    ps = request.portal_session
    resumes = (
        Resume.objects
        .filter(email__iexact=ps.email, is_deleted=False)
        .select_related('job')
        .order_by('-created_at')
    )

    applications = []
    for r in resumes:
        status_info = CANDIDATE_STATUSES.get(r.recruiter_status, {})
        step_num = status_info.get('step', 0)

        pipeline = []
        for key, label in PIPELINE_STEPS:
            s = CANDIDATE_STATUSES.get(key, {}).get('step', 0)
            if r.recruiter_status in ('rejected', 'withdrawn'):
                state = 'neutral'
            elif s < step_num:
                state = 'done'
            elif s == step_num:
                state = 'current'
            else:
                state = 'upcoming'
            pipeline.append({'key': key, 'label': label, 'state': state})

        pending_actions = []
        if hasattr(r, 'assessment_invitation'):
            inv = r.assessment_invitation
            if not inv.is_submitted and inv.otp_verified_at:
                pending_actions.append({
                    'label': 'Complete Assessment',
                    'url': f'/assessment/{inv.token}/',
                })
        if hasattr(r, 'employeeform'):
            ef = r.employeeform
            if not ef.is_submitted:
                pending_actions.append({
                    'label': 'Complete Information Form',
                    'url': f'/information-form/{ef.token}/',
                })

        applications.append({
            'resume': r,
            'status_label': status_info.get('label', r.get_recruiter_status_display()),
            'pipeline': pipeline,
            'pending_actions': pending_actions,
            'is_terminal': r.recruiter_status in ('hired', 'rejected', 'withdrawn'),
        })

    candidate_name = ''
    if resumes:
        candidate_name = resumes[0].candidate_name

    return render(request, 'candidate_portal/dashboard.html', {
        'applications': applications,
        'candidate_name': candidate_name,
        'email': ps.email,
        'phone': resumes[0].phone if resumes else '',
    })


@_require_portal_auth
def application_detail_view(request, uuid):
    ps = request.portal_session
    resume = get_object_or_404(
        Resume.objects.select_related('job'),
        uuid=uuid, email__iexact=ps.email, is_deleted=False,
    )

    status_info = CANDIDATE_STATUSES.get(resume.recruiter_status, {})
    step_num = status_info.get('step', 0)

    pipeline = []
    for key, label in PIPELINE_STEPS:
        s = CANDIDATE_STATUSES.get(key, {}).get('step', 0)
        if resume.recruiter_status in ('rejected', 'withdrawn'):
            state = 'neutral'
        elif s < step_num:
            state = 'done'
        elif s == step_num:
            state = 'current'
        else:
            state = 'upcoming'
        pipeline.append({'key': key, 'label': label, 'state': state})

    pending_actions = []
    if hasattr(resume, 'assessment_invitation'):
        inv = resume.assessment_invitation
        if not inv.is_submitted and inv.otp_verified_at:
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

    interviews = []
    for interview in resume.interviews.order_by('-scheduled_date', '-scheduled_time'):
        from datetime import datetime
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
        'pending_actions': pending_actions,
        'interviews': interviews,
        'is_terminal': resume.recruiter_status in ('hired', 'rejected', 'withdrawn'),
    })


def logout_view(request):
    sk = request.session.pop(PORTAL_SESSION_KEY, None)
    if sk:
        PortalSession.objects.filter(session_key=sk).delete()
    return redirect('candidate_portal:login')
