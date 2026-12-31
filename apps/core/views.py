import json
import logging
import os
import re
import uuid

from django import forms
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.template.loader import render_to_string
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from apps.rbac.permissions import perm_required
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm, SetPasswordForm
from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.http import JsonResponse, FileResponse, Http404, StreamingHttpResponse, HttpResponseBadRequest
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.utils.text import slugify
from zipstream import ZipStream
from django.db import connection
from django.conf import settings
from django_ratelimit.decorators import ratelimit
from config.client_ip import client_ip
from . import sources
from .models import Job, Resume, TalentMatch
from .services import jd_archetypes, talent_match
from .forms import JobForm, ResumeForm, ResumeEditForm
from .form_utils import form_errors_to_messages, clean_person_text
from .utils import candidate_initial, compute_file_hash

User = get_user_model()

logger = logging.getLogger(__name__)


def _validate_user_name_fields(request) -> bool:
    """Validate optional first/last name on user create; surfaces toast errors."""
    ok = True
    for label, raw in (
        ('First name', request.POST.get('first_name', '')),
        ('Last name', request.POST.get('last_name', '')),
    ):
        try:
            clean_person_text(raw)
        except forms.ValidationError as exc:
            messages.error(request, f'{label}: {exc.messages[0]}')
            ok = False
    return ok


# Large columns no list row shows: the CV text alone is several KB a row, and
# loading it for a 50-row page of a 10,000-CV job is most of the query's time.
# Anything a row template reads must not be in here, or each row costs a query.
HEAVY_RESUME_FIELDS = ('raw_text', 'screening_summary', 'reasoning', 'certifications', 'achievements',
                       'matched_skills', 'missing_skills', 'extracted_links')


def _ordered_active_resumes_queryset(resume_qs):
    return resume_qs.filter(is_deleted=False).defer(*HEAVY_RESUME_FIELDS).annotate(
        decision_rank=Case(
            When(recommendation='interview', then=Value(3)),
            When(recommendation='talent_pool', then=Value(2)),
            When(recommendation='reject', then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ),
    ).order_by('-decision_rank', '-final_score', '-created_at', '-pk')


PIPELINE_PAGE_SIZE = 50

# key: (label in the picker, note under the table title, order). The default
# keeps _ordered_active_resumes_queryset's decision-then-score order.
PIPELINE_SORTS = {
    'best': ('Final score', 'sorted by decision, then score', None),
    'newest': ('Latest CV', 'newest first', ('-created_at', '-pk')),
    'oldest': ('Oldest CV', 'oldest first', ('created_at', 'pk')),
    'name': ('Name (A–Z)', 'sorted by name', ('candidate_name', 'pk')),
}


def _pipeline_sort(request):
    value = request.GET.get('sort', 'best').strip()
    return value if value in PIPELINE_SORTS else 'best'


def _sorted_pipeline(resumes, sort):
    order = PIPELINE_SORTS[sort][2]
    return resumes.order_by(*order) if order else resumes


def _sort_context(sort):
    return {
        'sort': sort,
        'sort_note': PIPELINE_SORTS[sort][1],
        'sort_options': [{'value': key, 'label': label} for key, (label, _, _) in PIPELINE_SORTS.items()],
    }


def _pipeline_page(resumes, request):
    """One page of the pipeline table and where the next one starts. A job
    with a thousand CVs rendered every row at once: tens of megabytes of HTML
    that froze the browser."""
    try:
        offset = max(0, int(request.GET.get('offset', 0)))
    except ValueError:
        offset = 0
    # The table's numbering continues from the rows already on screen, which
    # can differ from the offset once some of them have left the filter.
    try:
        rank_base = max(0, int(request.GET.get('rank_from', offset)))
    except ValueError:
        rank_base = offset
    total = resumes.count()
    rows = list(resumes[offset:offset + PIPELINE_PAGE_SIZE])
    remaining = max(0, total - offset - len(rows))
    return {
        'rows': rows,
        'offset': offset,
        'rank_base': rank_base,
        'queue_count': total,
        'remaining': remaining,
        'next_offset': offset + len(rows) if remaining else None,
        'next_count': min(PIPELINE_PAGE_SIZE, remaining),
    }


def _recruiter_status_filter(request):
    """Validated recruiter-status filter for the pipeline table. Defaults to
    'new' so the page opens on the untriaged queue; 'all' disables filtering."""
    value = request.GET.get('recruiter_status', 'new').strip()
    valid = {c[0] for c in Resume.RECRUITER_STATUS_CHOICES}
    if value == 'all' or value in valid:
        return value
    return 'new'


SEEN_FILTERS = ('all', 'unseen', 'seen')


def _seen_filter(request):
    """Validated seen/unseen filter. Defaults to showing everything."""
    value = request.GET.get('seen', 'all').strip()
    return value if value in SEEN_FILTERS else 'all'


def _apply_seen_filter(resume_qs, value):
    if value in ('seen', 'unseen'):
        return resume_qs.filter(seen_status=value)
    return resume_qs


def _seen_counts(resume_qs):
    """Not seen / Seen for the rows the status filter and search leave, so the
    two chips always add up to the table's queue."""
    counts = resume_qs.order_by().aggregate(
        unseen_count=Count('id', filter=Q(seen_status='unseen')),
        seen_count=Count('id', filter=Q(seen_status='seen')),
    )
    return counts


def _pipeline_stats(resume_qs):
    # order_by() clears any inherited ordering so it doesn't leak into the
    # implicit GROUP BY; conditional Counts give exact per-decision totals.
    stats = resume_qs.order_by().aggregate(
        total=Count('id'),
        interview=Count('id', filter=Q(recommendation='interview')),
        talent_pool=Count('id', filter=Q(recommendation='talent_pool')),
        reject=Count('id', filter=Q(recommendation='reject')),
    )
    stats['undecided'] = (
        stats['total'] - stats['interview'] - stats['talent_pool'] - stats['reject']
    )
    return stats


def health_check(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({'status': 'ok'})
    except Exception as e:
        logger.error(f"Health check database connectivity failed: {e}")
        return JsonResponse({'status': 'error'}, status=503)


@perm_required("dashboard.view")
def dashboard(request):
    # Single-company internal tool: every authenticated recruiter sees all data.
    from . import dashboard as metrics

    context = metrics.build(request.user, request.GET)
    # order_by is not decoration: annotating drops Meta.ordering, and Resume's
    # Meta.ordering sorts by score, so "latest" has to be explicit.
    context['recent_jobs'] = Job.objects.annotate(
        resume_count=Count('resumes', filter=Q(resumes__is_deleted=False))
    ).order_by('-created_at')[:5]
    context['recent_resumes'] = Resume.objects.filter(
        job__is_deleted=False).select_related('job').only(
        'uuid', 'candidate_name', 'final_score', 'recommendation', 'tier', 'created_at',
        'job__title', 'job__slug').order_by('-created_at')[:5]
    from .models import Activity
    context['recent_activities'] = Activity.objects.select_related(
        'actor', 'resume', 'job').order_by('-created_at')[:15]
    return render(request, 'core/dashboard.html', context)


@perm_required("activity.view")
def activity_feed(request):
    from itertools import chain
    from .models import ResumeNote, StatusChange

    try:
        days = int(request.GET.get('days', 7))
    except (ValueError, TypeError):
        days = 7
    days = min(max(days, 1), 365)
    cutoff = timezone.now() - timezone.timedelta(days=days)

    status_changes = (
        StatusChange.objects
        .filter(created_at__gte=cutoff)
        .select_related('resume__job', 'changed_by')
        .order_by('-created_at')[:100]
    )

    notes = (
        ResumeNote.objects
        .filter(created_at__gte=cutoff)
        .select_related('resume__job', 'author')
        .order_by('-created_at')[:100]
    )

    events = sorted(
        chain(
            [{'type': 'status', 'ts': sc.created_at, 'obj': sc} for sc in status_changes],
            [{'type': 'note', 'ts': n.created_at, 'obj': n} for n in notes],
        ),
        key=lambda e: e['ts'],
        reverse=True,
    )[:100]

    return render(request, 'core/activity_feed.html', {
        'events': events,
        'days': days,
        'days_options': [7, 14, 30, 90],
    })


@perm_required("analytics.view")
def analytics_view(request):
    from django.db.models import Avg, Count, F, Q
    from django.db.models.functions import TruncDate
    from .models import StatusChange

    try:
        days = int(request.GET.get('days', 90))
    except (ValueError, TypeError):
        days = 90
    days = min(max(days, 1), 365)
    cutoff = timezone.now() - timezone.timedelta(days=days)
    job_slug = request.GET.get('job', '')
    job_filter = Q()
    selected_job = None
    if job_slug:
        selected_job = Job.objects.filter(slug=job_slug).first()
        if selected_job:
            job_filter = Q(job=selected_job)

    resumes_qs = Resume.objects.filter(created_at__gte=cutoff, is_deleted=False).filter(job_filter)

    source_stats = list(
        resumes_qs.values('source')
        .annotate(total=Count('id'), avg_score=Avg('final_score'))
        .order_by('-total')
    )

    status_changes_qs = StatusChange.objects.filter(
        created_at__gte=cutoff,
    ).select_related('resume')
    if selected_job:
        status_changes_qs = status_changes_qs.filter(resume__job=selected_job)

    hired_changes = status_changes_qs.filter(to_status='hired')
    time_to_hire_data = []
    for sc in hired_changes.select_related('resume')[:200]:
        delta = (sc.created_at - sc.resume.created_at).days
        time_to_hire_data.append(delta)

    avg_time_to_hire = round(sum(time_to_hire_data) / len(time_to_hire_data), 1) if time_to_hire_data else None

    stage_counts = {}
    stage_order = ['new', 'shortlisted', 'phone_screen', 'assessment', 'interviewing',
                   'selected', 'info_received', 'bgv_completed', 'offer_extended',
                   'pre_onboarding', 'hired']
    for stage in stage_order:
        stage_counts[stage] = resumes_qs.filter(recruiter_status=stage).count()

    conversion_rates = []
    for i in range(len(stage_order) - 1):
        from_count = sum(stage_counts[s] for s in stage_order[i:])
        to_count = sum(stage_counts[s] for s in stage_order[i + 1:])
        rate = round(to_count * 100 / from_count, 1) if from_count else 0
        conversion_rates.append({
            'from': stage_order[i],
            'to': stage_order[i + 1],
            'from_label': dict(Resume.RECRUITER_STATUS_CHOICES).get(stage_order[i], stage_order[i]),
            'to_label': dict(Resume.RECRUITER_STATUS_CHOICES).get(stage_order[i + 1], stage_order[i + 1]),
            'rate': rate,
            'from_count': from_count,
            'to_count': to_count,
        })

    daily_apps = list(
        resumes_qs
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(count=Count('id'))
        .order_by('day')
    )
    max_daily = max((d['count'] for d in daily_apps), default=1)

    jobs = Job.objects.order_by('title')

    return render(request, 'core/analytics.html', {
        'source_stats': source_stats,
        'avg_time_to_hire': avg_time_to_hire,
        'time_to_hire_count': len(time_to_hire_data),
        'conversion_rates': conversion_rates,
        'daily_apps': daily_apps,
        'days': days,
        'days_options': [30, 60, 90, 180, 365],
        'jobs': jobs,
        'selected_job': selected_job,
        'total_applications': resumes_qs.count(),
        'total_hired': stage_counts.get('hired', 0),
        'total_rejected': resumes_qs.filter(recruiter_status='rejected').count(),
        'max_daily': max_daily,
        'daily_apps_last_day': daily_apps[-1]['day'] if daily_apps else None,
    })


@perm_required("jobs.view")
def job_list(request):
    from django.core.paginator import Paginator

    jobs = Job.objects.annotate(
        resume_count=Count('resumes', filter=Q(resumes__is_deleted=False))
    )

    search_query = request.GET.get('q', '').strip()
    if search_query:
        jobs = jobs.filter(
            Q(title__icontains=search_query) |
            Q(description__icontains=search_query)
        )

    # Only known values reach the template, which puts this one in an Alpine
    # expression: anything else is treated as "all".
    status_filter = request.GET.get('status', 'active').strip()
    if status_filter in ['active', 'draft', 'closed']:
        jobs = jobs.filter(status=status_filter)
    else:
        status_filter = 'all'

    jobs = jobs.order_by('-created_at')

    paginator = Paginator(jobs, 10)
    page_obj = paginator.get_page(request.GET.get('page', 1))

    # The three preview initials per job, in pipeline order, from one query
    # that numbers each job's candidates and keeps the first three: loading
    # every CV of a 10,000-CV job to show three letters is what this replaces.
    from django.db.models import Window
    from django.db.models.functions import RowNumber
    page_jobs = list(page_obj.object_list)
    firsts = (_ordered_active_resumes_queryset(Resume.objects.filter(job__in=page_jobs))
              .annotate(position=Window(RowNumber(), partition_by=[F('job_id')], order_by=[
                  F('decision_rank').desc(), F('final_score').desc(), F('created_at').desc(), F('pk').desc()]))
              .filter(position__lte=3).order_by('job_id', 'position')
              .values_list('job_id', 'candidate_name'))
    initials = {}
    for job_id, name in firsts:
        initials.setdefault(job_id, []).append(candidate_initial(name))
    for job in page_jobs:
        job.preview_initials = initials.get(job.pk, [])

    context = {
        'jobs': page_obj,
        'page_obj': page_obj,
        'search_query': search_query,
        'status_filter': status_filter,
        'has_active_filter': 'status' in request.GET,
    }
    return render(request, 'core/job_list.html', context)


@perm_required("jobs.add")
def job_create(request):
    if request.method == 'POST':
        form = JobForm(request.POST, request.FILES)
        if form.is_valid():
            job = form.save(commit=False)
            job.owner = request.user
            job.save()
            talent_match.on_job_saved(job, was_active=False)
            messages.success(request, 'Job created successfully!')
            return redirect('core:job_detail', slug=job.slug)
        else:
            form_errors_to_messages(request, form)
    else:
        form = JobForm()
    return render(request, 'core/job_form.html', {
        'form': form, 'title': 'Post New Job',
        'jd_formats': jd_archetypes.choices(),
    })


@perm_required("jobs.view")
def job_detail(request, slug):
    job = get_object_or_404(Job, slug=slug)
    resumes = _ordered_active_resumes_queryset(job.resumes).prefetch_related('interviews__evaluations')

    # The stat cards describe the whole pipeline, so they are taken before any
    # filter narrows the rows below: the template hides the table when
    # pipeline_stats.total is zero, and a search matching nobody must say
    # "No candidates match", not "No applicants yet".
    pipeline_stats = _pipeline_stats(resumes)

    search_q = request.GET.get('q', '').strip()
    if search_q:
        resumes = resumes.filter(
            Q(candidate_name__icontains=search_q) |
            Q(email__icontains=search_q) |
            Q(phone__icontains=search_q)
        )

    status_filter = _recruiter_status_filter(request)
    if status_filter != 'all':
        resumes = resumes.filter(recruiter_status=status_filter)

    source_filter = request.GET.get('source', '').strip()
    if source_filter:
        resumes = resumes.filter(source=source_filter)
    min_score = request.GET.get('min_score', '').strip()
    max_score = request.GET.get('max_score', '').strip()
    if min_score:
        try:
            resumes = resumes.filter(final_score__gte=float(min_score))
        except ValueError:
            pass
    if max_score:
        try:
            resumes = resumes.filter(final_score__lte=float(max_score))
        except ValueError:
            pass

    seen_counts = _seen_counts(resumes)
    seen_filter = _seen_filter(request)
    resumes = _apply_seen_filter(resumes, seen_filter)
    sort = _pipeline_sort(request)
    resumes = _sorted_pipeline(resumes, sort)

    # Counts for the "Download CVs" menu — only resumes that actually have a file.
    with_files = (
        Resume.objects.filter(job=job, is_deleted=False)
        .exclude(file='').exclude(file__isnull=True)
    )
    download_counts = with_files.aggregate(
        total=Count('id'),
        shortlisted=Count('id', filter=Q(recommendation__in=['interview', 'talent_pool'])),
        interview=Count('id', filter=Q(recommendation='interview')),
        talent_pool=Count('id', filter=Q(recommendation='talent_pool')),
        reject=Count('id', filter=Q(recommendation='reject')),
    )

    return render(
        request,
        'core/job_detail.html',
        {
            'job': job,
            'resumes': resumes,
            **_pipeline_page(resumes, request),
            **_sort_context(sort),
            'status_option_catalog': Resume.status_option_catalog(),
            'pipeline_stats': pipeline_stats,
            'search_q': search_q,
            'recruiter_status_filter': status_filter,
            'seen_filter': seen_filter,
            **seen_counts,
            'recruiter_status_options': [
                {'value': value, 'label': label, 'tone': Resume.RECRUITER_STATUS_TONES.get(value, 'zinc')}
                for value, label in Resume.RECRUITER_STATUS_CHOICES
            ],
            'source_filter': source_filter,
            'min_score': min_score,
            'max_score': max_score,
            'source_options': sources.CHOICES,
            'talent_matches': talent_match.summary(job),
            'tracked_links': sources.tracked_links(request, job),
            'total_count': download_counts['total'],
            'shortlisted_count': download_counts['shortlisted'],
            'interview_count': download_counts['interview'],
            'talent_pool_count': download_counts['talent_pool'],
            'reject_count': download_counts['reject'],
        },
    )


@perm_required("jobs.edit")
def job_edit(request, slug):
    job = get_object_or_404(Job, slug=slug)
    was_active = job.status == 'active'
    if request.method == 'POST':
        form = JobForm(request.POST, request.FILES, instance=job)
        if form.is_valid():
            form.save()
            talent_match.on_job_saved(job, was_active=was_active)
            messages.success(request, 'Job updated successfully!')
            return redirect('core:job_detail', slug=job.slug)
        else:
            form_errors_to_messages(request, form)
    else:
        form = JobForm(instance=job)
    return render(request, 'core/job_form.html', {
        'form': form, 'title': 'Edit Job', 'job': job,
        'jd_formats': jd_archetypes.choices(),
    })


@perm_required("jobs.delete")
def job_delete(request, slug):
    job = get_object_or_404(Job, slug=slug)
    if request.method == 'POST':
        # Its candidates leave the process too: scheduled interviews are
        # cancelled (the panel is told) and open links are closed.
        from apps.core.status import close_open_steps_for_job
        close_open_steps_for_job(job)
        job.soft_delete()
        messages.success(request, f'Job "{job.title}" deleted successfully!')
        return redirect('core:job_list')
    return render(request, 'core/confirm_delete.html', {'object': job, 'type': 'job'})


@perm_required("candidates.view")
def pipeline_search(request, job_slug):
    job = get_object_or_404(Job, slug=job_slug)
    search_q = request.GET.get('q', '').strip()
    resumes = _ordered_active_resumes_queryset(job.resumes).prefetch_related('interviews__evaluations')
    if search_q:
        resumes = resumes.filter(
            Q(candidate_name__icontains=search_q) |
            Q(email__icontains=search_q) |
            Q(phone__icontains=search_q)
        )
    status_filter = _recruiter_status_filter(request)
    if status_filter != 'all':
        resumes = resumes.filter(recruiter_status=status_filter)

    tier_filter = request.GET.get('tier', '').strip()
    if tier_filter in ('top', 'mid', 'low'):
        resumes = resumes.filter(tier=tier_filter)
    recommendation_filter = request.GET.get('recommendation', '').strip()
    if recommendation_filter in ('interview', 'talent_pool', 'reject'):
        resumes = resumes.filter(recommendation=recommendation_filter)
    source_filter = request.GET.get('source', '').strip()
    if source_filter:
        resumes = resumes.filter(source=source_filter)
    score_min = request.GET.get('score_min', '').strip()
    score_max = request.GET.get('score_max', '').strip()
    if score_min and score_min.replace('.', '', 1).isdigit():
        resumes = resumes.filter(final_score__gte=float(score_min))
    if score_max and score_max.replace('.', '', 1).isdigit():
        resumes = resumes.filter(final_score__lte=float(score_max))

    seen_counts = _seen_counts(resumes)
    seen_filter = _seen_filter(request)
    resumes = _apply_seen_filter(resumes, seen_filter)
    sort = _pipeline_sort(request)
    resumes = _sorted_pipeline(resumes, sort)
    return render(request, 'core/partials/pipeline_search_results.html', {
        'resumes': resumes,
        **_pipeline_page(resumes, request),
        **_sort_context(sort),
        **seen_counts,
        'oob_summary': True,
        'search_q': search_q,
        'recruiter_status_filter': status_filter,
        'tier_filter': tier_filter,
        'recommendation_filter': recommendation_filter,
        'score_min': score_min,
        'score_max': score_max,
        'seen_filter': seen_filter,
        'job': job,
    })


@perm_required("candidates.view")
def pipeline_suggestions(request, job_slug):
    job = get_object_or_404(Job, slug=job_slug)
    search_q = request.GET.get('q', '').strip()
    suggestions = []
    if search_q:
        qs = _ordered_active_resumes_queryset(job.resumes).filter(
            Q(candidate_name__icontains=search_q) |
            Q(email__icontains=search_q) |
            Q(phone__icontains=search_q)
        )
        status_filter = _recruiter_status_filter(request)
        if status_filter != 'all':
            qs = qs.filter(recruiter_status=status_filter)
        suggestions = list(qs.values('uuid', 'candidate_name', 'email', 'phone', 'recruiter_status')[:6])
        labels = dict(Resume.RECRUITER_STATUS_CHOICES)
        for s in suggestions:
            status = s['recruiter_status'] or 'new'
            s['status_label'] = labels.get(status, 'New')
            s['status_tone'] = Resume.RECRUITER_STATUS_TONES.get(status, 'zinc')
    return render(request, 'core/partials/pipeline_suggestions.html', {
        'suggestions': suggestions,
        'search_q': search_q,
    })


@perm_required("candidates.add")
def resume_create(request, job_slug):
    job = get_object_or_404(Job, slug=job_slug)

    if job.status != 'active':
        status_label = 'Draft' if job.status == 'draft' else 'Closed'
        messages.error(request, f'Cannot add resume. This job is currently {status_label}.')
        return redirect('core:job_detail', slug=job_slug)

    if request.method == 'POST':
        form = ResumeForm(request.POST, request.FILES, with_source=True)
        if form.is_valid():
            uploaded_file = request.FILES.get('file')
            file_hash = compute_file_hash(uploaded_file) if uploaded_file else ''

            if file_hash and Resume.objects.filter(job=job, file_hash=file_hash, is_deleted=False).exists():
                messages.error(request, 'This resume file has already been submitted for this job.')
                return render(request, 'core/resume_form.html', {'form': form, 'job': job, 'title': 'Add Resume'})

            resume = form.save(commit=False)
            resume.job = job
            resume.file_hash = file_hash
            resume.screening_status = 'processing'
            resume.save()

            from apps.core.services.screening_queue import queue_screening
            queue_screening(resume.id)

            messages.success(
                request,
                'Resume added. AI screening is running in the background, the pipeline row will refresh automatically.',
            )
            return redirect('core:job_detail', slug=job_slug)
        else:
            form_errors_to_messages(request, form)
    else:
        form = ResumeForm(with_source=True)
    return render(request, 'core/resume_form.html', {'form': form, 'job': job, 'title': 'Add Resume'})


def _build_activity_timeline(resume):
    from apps.interviews.models import Interview
    from apps.offer_letters.models import OfferLetter

    events = []

    for sc in resume.status_changes.select_related('changed_by').order_by('-created_at')[:50]:
        by = None
        if sc.source == 'auto':
            by = 'System'
        elif sc.changed_by:
            by = sc.changed_by.get_full_name() or sc.changed_by.username
        events.append({
            'type': 'status', 'timestamp': sc.created_at,
            'title': sc.to_label,
            'detail': f'from {sc.from_label}' if sc.from_status else '',
            'by': by,
        })

    for note in resume.notes.select_related('author').order_by('-created_at')[:30]:
        events.append({
            'type': 'note', 'timestamp': note.created_at,
            'title': 'Note added',
            'detail': (note.text or '')[:120],
            'by': (note.author.get_full_name() or note.author.username) if note.author else None,
        })

    for iv in Interview.objects.filter(resume=resume).order_by('-created_at')[:20]:
        label = iv.get_status_display() if hasattr(iv, 'get_status_display') else iv.status
        events.append({
            'type': 'interview', 'timestamp': iv.created_at,
            'title': f'Interview {label}',
            'detail': f'{iv.get_phase_display()} · {iv.scheduled_date}' if iv.scheduled_date else iv.get_phase_display(),
            'by': None,
        })

    for ol in OfferLetter.objects.filter(resume=resume).select_related('created_by').order_by('-created_at')[:10]:
        events.append({
            'type': 'offer', 'timestamp': ol.created_at,
            'title': f'Offer {ol.get_status_display()}',
            'detail': f'Sent {ol.sent_at.strftime("%-d %b %Y")}' if ol.sent_at else '',
            'by': (ol.created_by.get_full_name() or ol.created_by.username) if ol.created_by else None,
        })

    eif = getattr(resume, 'employee_form', None)
    if eif and eif.invited_at:
        events.append({
            'type': 'form', 'timestamp': eif.invited_at,
            'title': 'Information form sent',
            'detail': '', 'by': None,
        })
        if eif.is_submitted and eif.submitted_at:
            events.append({
                'type': 'form', 'timestamp': eif.submitted_at,
                'title': 'Information form submitted',
                'detail': '', 'by': None,
            })

    events.sort(key=lambda e: e['timestamp'], reverse=True)
    return events[:60]


def _candidate_forms_context(request, resume) -> dict:
    """Everything the three form cards on the candidate page need.

    Shared with `resume_forms`, which re-renders the same block after a status
    change: what these cards show depends on `recruiter_status`, so the two must
    build it identically or the refreshed version would disagree with the page.
    """
    from apps.hr_verification.views import STATUSES_ALLOWING_START
    from apps.reference_checks import services as reference_services
    from apps.sei_assessment import instruments

    # The assessment goes out on Assessment / Test and stays resendable through
    # the rest of the pipeline rather than vanishing at the next stage.
    from apps.core.status import ASSESSMENT_OPEN as SEI_STATUSES_ALLOWING_SEND
    from apps.core.status import INFORMATION_FORM_OPEN

    # One row per assessment the job asks for, whether or not it has been sent
    # yet, so the recruiter sees the whole set rather than only what exists.
    from apps.sei_assessment.services import finalise_if_time_is_up
    invitation = getattr(resume, 'assessment_invitation', None)
    sittings = {a.instrument: a for a in resume.sittings.select_related('invitation')}
    # Close any part whose clock ran out, so HR never reads "In progress" for a
    # candidate who stopped minutes ago and the sweep has not reached yet.
    for sitting in sittings.values():
        finalise_if_time_is_up(sitting)
    job_assessments = [
        {'spec': instruments.get(key), 'sitting': sittings.get(key)}
        for key in instruments.clean_keys(resume.job.assessments)
    ]
    # A sitting for an instrument the job no longer asks for still has to be
    # readable -- the candidate sat it, and the result is part of their file.
    job_assessments += [
        {'spec': instruments.get(key), 'sitting': sitting, 'dropped': True}
        for key, sitting in sittings.items()
        if key not in set(resume.job.assessments or ()) and key in instruments.REGISTRY
    ]
    # In the order the candidate takes them, numbered as the portal numbers
    # them ("Part 2"), so the number a candidate quotes finds the right row.
    rank = {key: i for i, key in enumerate(instruments.ORDER)}
    job_assessments.sort(key=lambda row: rank[row['spec'].key])
    part_numbers = {s.pk: n for n, s in enumerate(
        invitation.ordered_sittings() if invitation else [], start=1)}
    for row in job_assessments:
        row['part'] = part_numbers.get(row['sitting'].pk) if row['sitting'] else None

    activity = _build_activity_timeline(resume)

    return {
        'resume': resume,
        'activity_timeline': activity,
        'status_history': list(resume.status_changes.select_related('changed_by')[:30]),
        'show_checklist': resume.recruiter_status in ('offer_extended', 'pre_onboarding', 'hired'),
        'show_rejection': resume.recruiter_status == 'rejected' or bool(resume.rejection_email_sent_at),
        'reference_checks': reference_services.summarise(resume),
        # None until the candidate is shortlisted; the section renders a
        # "not sent yet" state rather than being hidden, so the recruiter can
        # always see where the information form stands.
        'employee_form': getattr(resume, 'employee_form', None),
        # The HR sections render only for HR staff — they hold police
        # verification and adverse findings, which ordinary recruiters must not
        # see even as a status chip.
        'hr_verification': getattr(resume, 'hr_verification', None),
        'candidate_mapping': getattr(resume, 'candidate_mapping', None),
        'hr_verification_visible': bool(
            request.user.is_staff or request.user.is_superuser
        ),
        'hr_verification_can_start': (
            resume.recruiter_status in STATUSES_ALLOWING_START
        ),
        # The assessments go out on shortlisting, but the card stays visible
        # from then on so HR can resend or read a result.
        'job_assessments': job_assessments,
        'assessment_invitation': invitation,
        'sei_can_send': resume.recruiter_status in SEI_STATUSES_ALLOWING_SEND,
        'eif_can_send': resume.recruiter_status in INFORMATION_FORM_OPEN,
        'sei_has_pending': any(
            not (e['sitting'] and e['sitting'].is_valid_result)
            for e in job_assessments if not e.get('dropped')),
        'sei_needs_retake': any(
            e['sitting'] and e['sitting'].needs_retaking
            for e in job_assessments if not e.get('dropped')),
    }


def _render_candidate_forms(request, resume, toast=None):
    response = render(request, 'core/partials/candidate_forms.html',
                      _candidate_forms_context(request, resume))
    # The header's status control goes along out of band: finishing the
    # checklist unlocks Onboarded there, which would otherwise stay greyed out
    # until a reload.
    response.write(render_to_string('core/partials/recruiter_status_control.html',
                                    {'resume': resume, 'status_context': 'card', 'status_oob': True},
                                    request=request))
    if toast:
        response['HX-Trigger'] = json.dumps({'toast': {'level': toast[0], 'text': toast[1]}})
    return response


@perm_required("candidates.edit")
@require_POST
def resume_onboarding_toggle(request, uuid):
    """Tick or untick one Pre-Onboarding checklist item, recording who and when."""
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    key = request.POST.get('item', '')
    if key not in dict(Resume.ONBOARDING_CHECKLIST):
        return HttpResponseBadRequest('Unknown checklist item.')
    toast = None
    if resume.recruiter_status == 'hired' and key in (resume.onboarding_checklist or {}):
        # Onboarded is only allowed with every item done; taking one back would
        # leave an Onboarded candidate with an open checklist.
        toast = ('error', 'The candidate is already Onboarded, so the checklist is locked.')
    else:
        from django.db import transaction as db_transaction
        with db_transaction.atomic():
            locked = Resume.objects.select_for_update().get(pk=resume.pk)
            checklist = dict(locked.onboarding_checklist or {})
            if key in checklist:
                checklist.pop(key)
            else:
                checklist[key] = {'at': timezone.now().isoformat(), 'by': request.user.pk,
                                  'by_name': request.user.get_full_name() or request.user.username}
            locked.onboarding_checklist = checklist
            locked.save(update_fields=['onboarding_checklist', 'updated_at'])
        resume = locked
    if request.headers.get('HX-Request'):
        return _render_candidate_forms(request, resume, toast)
    if toast:
        messages.error(request, toast[1])
    return redirect('core:resume_detail', uuid=uuid)


@perm_required("candidates.edit")
@require_POST
def resume_rejection_send(request, uuid):
    """Queue the rejection email for a candidate marked Rejected."""
    from apps.core.tasks import send_rejection_email
    from apps.core.utils import claim_send, queue_task
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    if resume.recruiter_status != 'rejected':
        toast = ('error', 'Mark the candidate Rejected before sending the rejection email.')
    elif resume.rejection_email_sent_at:
        toast = ('info', 'The rejection email was already sent.')
    elif not (resume.email or '').strip():
        toast = ('error', f'{resume.candidate_name} has no email address on file.')
    elif not claim_send('rejection', resume.pk, seconds=60):
        toast = ('info', 'The rejection email is already on its way.')
    else:
        # Cleared before queueing: the task records its own failure afterwards.
        Resume.objects.filter(pk=resume.pk).update(rejection_email_error='')
        if queue_task(send_rejection_email, resume.pk, request.user.pk):
            toast = ('success', f'Rejection email queued for {resume.email}.')
        else:
            toast = ('error', 'The email could not be queued right now. Try again in a minute.')
        resume.refresh_from_db()
    if request.headers.get('HX-Request'):
        return _render_candidate_forms(request, resume, toast)
    (messages.error if toast[0] == 'error' else messages.success)(request, toast[1])
    return redirect('core:resume_detail', uuid=uuid)


@perm_required("candidates.view")
def resume_detail(request, uuid):
    resume = get_object_or_404(
        Resume.objects.select_related('job', 'job__owner')
        .prefetch_related('status_changes__changed_by', 'notes__author',
                          'sittings__invitation', 'interviews'),
        uuid=uuid)
    _mark_seen(resume)
    from .models import log_audit
    log_audit(resume=resume, user=request.user, action='view', request=request)
    ctx = _candidate_forms_context(request, resume)
    if resume.email:
        ctx['cross_applications'] = (
            Resume.objects
            .filter(email__iexact=resume.email, is_deleted=False)
            .exclude(pk=resume.pk)
            .select_related('job')
            .order_by('-created_at')[:10]
        )
    if request.GET.get('print') == '1':
        return render(request, 'core/resume_print.html', ctx)
    return render(request, 'core/resume_detail.html', ctx)


@perm_required("candidates.view")
def resume_forms(request, uuid):
    """The three form cards, re-rendered after a recruiter-status change.

    A status change sends the information form and opens the HR instruments, so
    the cards are fetched again on the `recruiter-status-changed` event.

    The fragment's wrapper sets hx-target / hx-select itself and disinherits
    them: <body> is hx-boosted onto #main-content, and inheriting either way
    would paste a whole page into the card, or this card over the page.
    """
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    return render(request, 'core/partials/candidate_forms.html',
                  _candidate_forms_context(request, resume))


@perm_required("candidates.edit")
def resume_edit(request, uuid):
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    SCORE_FIELDS = {'experience_score', 'education_score', 'skills_score',
                    'certification_score', 'achievement_score', 'final_score'}
    if request.method == 'POST':
        seen_now = ResumeEditForm.score_signature(resume)
        screening_busy = resume.screening_status in ('pending', 'processing')
        form = ResumeEditForm(request.POST, request.FILES, instance=resume)
        if form.is_valid():
            changed = {f for f in form.changed_data if f in SCORE_FIELDS}
            if changed and (screening_busy or form.cleaned_data.get('scores_seen') != seen_now):
                # Screening ran while the page was open: keep its scores and
                # drop the ones typed over the stale page.
                fresh = Resume.objects.filter(pk=resume.pk).values(*SCORE_FIELDS).first() or {}
                for field in changed:
                    setattr(form.instance, field, fresh.get(field))
                changed = set()
                messages.warning(request, 'The scores changed while this page was open, so your '
                                          'score edits were not saved. Open Edit again to adjust them.')
            new_file = 'file' in form.changed_data
            if new_file:
                file_hash = compute_file_hash(request.FILES['file'])
                if Resume.objects.filter(job=resume.job, file_hash=file_hash,
                                         is_deleted=False).exclude(pk=resume.pk).exists():
                    messages.error(request, 'This resume file has already been submitted for this job.')
                    return render(request, 'core/resume_edit_form.html', {
                        'form': form, 'job': resume.job, 'title': 'Edit Resume', 'resume': resume})
            instance = form.save(commit=False)
            if new_file:
                # A new CV is a new document: the cached text and hash belong to
                # the old one, and screening must read the file now attached.
                instance.file_hash = file_hash
                instance.raw_text = ''
                instance.screening_status = 'processing'
            if changed:
                instance.score_manually_edited = True
                instance.score_edited_at = timezone.now()
                instance.score_edited_by = request.user
                # Keep tier + recommendation consistent with the (edited) final score,
                # using the same thresholds the AI screener applies (rank_node).
                cfg = settings.AI_SCREENING_CONFIG
                score = instance.final_score
                if score is None:
                    pass
                elif score >= cfg['TOP_TIER_THRESHOLD']:
                    instance.tier, instance.recommendation = 'top', 'interview'
                elif score >= cfg['MID_TIER_THRESHOLD']:
                    instance.tier, instance.recommendation = 'mid', 'talent_pool'
                else:
                    instance.tier, instance.recommendation = 'low', 'reject'
            # Only what this edit changed: a status move or a screening result
            # that landed while the page was open must not be written back over.
            update_fields = {f for f in form.changed_data if f in form._meta.fields and f != 'file'} | {'updated_at'}
            if new_file:
                update_fields |= {'file', 'file_name', 'file_type', 'file_hash', 'raw_text', 'screening_status'}
            if changed:
                update_fields |= {'score_manually_edited', 'score_edited_at', 'score_edited_by',
                                  'tier', 'recommendation'}
            instance.save(update_fields=sorted(update_fields))
            if 'email' in form.changed_data:
                from apps.core.utils import revoke_candidate_links
                if revoke_candidate_links(instance):
                    messages.warning(request, 'The email address changed, so the links already sent to the '
                                              'old address were closed. Send the information form or the '
                                              'assessment again to reach the new address.')
            if new_file:
                from apps.core.services.screening_queue import queue_screening
                queue_screening(instance.id)
                messages.success(request, 'Resume updated. The new file is being screened again.')
            else:
                messages.success(request, 'Resume updated successfully!')
            return redirect('core:resume_detail', uuid=uuid)
        else:
            form_errors_to_messages(request, form)
    else:
        form = ResumeEditForm(instance=resume)
    return render(request, 'core/resume_edit_form.html', {'form': form, 'job': resume.job, 'title': 'Edit Resume', 'resume': resume})


@perm_required("candidates.delete")
def resume_delete(request, uuid):
    resume = get_object_or_404(Resume, uuid=uuid)
    job_slug = resume.job.slug
    if request.method == 'POST':
        # A deleted candidate's interviews would otherwise stay in everyone's
        # calendar, and their reminders are skipped without a word.
        from apps.core.status import _close_open_steps
        _close_open_steps(resume)
        resume.soft_delete()
        messages.success(request, f'Resume for "{resume.candidate_name}" deleted successfully!')
        return redirect('core:job_detail', slug=job_slug)
    return render(request, 'core/confirm_delete.html', {'object': resume, 'type': 'resume', 'job_slug': job_slug})


# Media subdirectory only HR may read. Must match
# hr_verification.models.upload_to, which is what puts files there.
HR_ONLY_MEDIA_DIR = 'hr_verifications'


@perm_required("candidates.view")
@ratelimit(key='user', rate='60/m', block=True)
def serve_protected_media(request, path):
    full_path = os.path.join(settings.MEDIA_ROOT, path)
    # os.sep prevents path traversal into sibling directories (e.g. /media/../secrets)
    media_root = os.path.abspath(settings.MEDIA_ROOT) + os.sep
    resolved = os.path.abspath(full_path)
    if not resolved.startswith(media_root):
        raise Http404

    # HR background-check evidence (agency reports, police verification papers)
    # is HR-only, unlike the candidate documents every recruiter works with.
    # Checked against the *resolved* path, never the requested one:
    # /media/resumes/../hr_verifications/... names the same file and would walk
    # straight past a check on the raw URL.
    relative = os.path.relpath(resolved, media_root)
    if relative.split(os.sep)[0] == HR_ONLY_MEDIA_DIR and not (
        request.user.is_staff or request.user.is_superuser
    ):
        raise Http404

    if not os.path.isfile(full_path):
        raise Http404
    # Inline rendering is opt-in per request and restricted to formats a browser
    # displays without executing anything author-controlled. Images are included
    # so recruiters can actually look at an NID scan or certificate photo instead
    # of downloading it. SVG and HTML are deliberately absent — both can carry
    # script and would run against this origin. Office documents stay downloads
    # because no browser renders them anyway.
    INLINE_SAFE_SUFFIXES = ('.pdf', '.jpg', '.jpeg', '.png', '.webp')
    inline = (
        request.GET.get('inline') == '1'
        and full_path.lower().endswith(INLINE_SAFE_SUFFIXES)
    )
    # Who opened which document: NID scans and HR evidence need an access trail.
    logger.info('media.served user=%s path=%s inline=%s', request.user.pk, relative, inline)
    response = FileResponse(open(full_path, 'rb'), as_attachment=not inline)
    # Candidate PII and HR evidence: NID scans, signatures, agency reports. Kept
    # out of shared caches and off disk, so a document does not outlive the
    # session that was allowed to see it.
    response['Cache-Control'] = 'private, no-store, max-age=0'
    if inline:
        response['X-Frame-Options'] = 'SAMEORIGIN'
        response['Content-Security-Policy'] = (
            "default-src 'none'; img-src 'self'; object-src 'self'; "
            "frame-ancestors 'self'"
        )
        # Stop a mislabelled file from being sniffed into something executable.
        response['X-Content-Type-Options'] = 'nosniff'
    return response


@perm_required("candidates.view")
def resume_status_fragment(request, uuid):
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    # oob=True so the response also OOB-refreshes the header action button as
    # screening transitions (e.g. processing -> completed/failed).
    return render(request, 'core/partials/resume_status.html', {'resume': resume, 'oob': True})


@perm_required("candidates.view")
def pipeline_poll(request, job_slug):
    """One request refreshes every row still being screened or verified.

    The table sends "pk:rank" for each such row it shows, every few seconds,
    instead of each row polling for itself; the rows come back as out-of-band
    swaps with the counters above the table.
    """
    job = get_object_or_404(Job, slug=job_slug)
    ranks = {}
    for pair in request.GET.get('ids', '').split(',')[:PIPELINE_PAGE_SIZE * 4]:
        pk, _, rank = pair.partition(':')
        if pk.isdecimal():
            ranks[int(pk)] = int(rank) if rank.isdecimal() else None
    resumes = (Resume.objects.filter(job=job, pk__in=ranks).select_related('job')
               .prefetch_related('interviews__evaluations'))
    return render(request, 'core/partials/pipeline_poll.html', {
        'rows': [(r, ranks[r.pk]) for r in sorted(resumes, key=lambda r: list(ranks).index(r.pk))],
        'pipeline_stats': _pipeline_stats(_ordered_active_resumes_queryset(job.resumes)),
        'sort': _pipeline_sort(request),
        'job': job,
    })


@perm_required("candidates.view")
def resume_row_fragment(request, uuid):
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    ordered = _ordered_active_resumes_queryset(resume.job.resumes)
    # Recompute pipeline stats so the polling response can OOB-refresh the
    # "pending screening" badge as rows finish (otherwise it goes stale).
    pipeline_stats = _pipeline_stats(ordered)
    # A polled row keeps its rank badge. A filtered table numbers its own rows
    # and sends that rank back; otherwise it is recomputed over the whole job.
    shown = request.GET.get('rank', '')
    if shown.isdecimal():
        rank = int(shown)
    else:
        ordered_ids = list(ordered.values_list('id', flat=True))
        try:
            rank = ordered_ids.index(resume.id) + 1
        except ValueError:
            rank = None
    return render(
        request,
        'core/partials/resume_row.html',
        {'resume': resume, 'rank': rank, 'sort': _pipeline_sort(request), 'pipeline_stats': pipeline_stats,
         'is_fragment': True},
    )


@perm_required("candidates.add")
def resume_bulk_create(request, job_slug):
    job = get_object_or_404(Job, slug=job_slug)

    if job.status != 'active':
        status_label = 'Draft' if job.status == 'draft' else 'Closed'
        messages.error(request, f'Cannot add resumes. This job is currently {status_label}.')
        return redirect('core:job_detail', slug=job_slug)

    if request.method == 'POST':
        files = request.FILES.getlist('files')

        bulk_context = {'job': job, 'source_choices': sources.RECRUITER_CHOICES}
        if not files:
            messages.error(request, 'Please select at least one file.')
            return render(request, 'core/resume_bulk_form.html', bulk_context)

        if len(files) > 20:
            messages.error(request, 'Maximum 20 files per upload.')
            return render(request, 'core/resume_bulk_form.html', bulk_context)

        source, source_detail = sources.for_recruiter(
            request.POST.get('source'), request.POST.get('source_detail'))

        from apps.core.services.screening_queue import queue_screening

        ALLOWED = {'pdf', 'docx'}
        MAX_SIZE = 5 * 1024 * 1024
        MAGIC = {'pdf': b'%PDF', 'docx': b'PK\x03\x04'}

        queued = 0
        broker_down = 0
        skipped = []

        for file in files:
            if file.size > MAX_SIZE:
                skipped.append(f'"{file.name}" exceeds the 5 MB limit')
                continue

            _, raw_ext = os.path.splitext(file.name)
            ext = raw_ext.lstrip('.').lower()
            if ext not in ALLOWED:
                skipped.append(f'"{file.name}" - only PDF or DOCX supported')
                continue

            file.seek(0)
            header = file.read(8)
            file.seek(0)
            if not header.startswith(MAGIC[ext]):
                skipped.append(f'"{file.name}" - file content does not match {ext.upper()} format')
                continue

            from apps.core.services.malware_scan import scan_upload
            from django.core.exceptions import ValidationError as _ScanRejected
            try:
                scan_upload(file)
            except _ScanRejected:
                skipped.append(f'"{file.name}" - rejected by the virus scanner')
                continue

            file_hash = compute_file_hash(file)
            if Resume.objects.filter(job=job, file_hash=file_hash, is_deleted=False).exists():
                skipped.append(f'"{file.name}" - already submitted for this job')
                continue

            safe_basename = os.path.basename(file.name)
            candidate_name = os.path.splitext(safe_basename)[0].replace('_', ' ').replace('-', ' ').strip()[:255] or 'Unknown'

            resume = Resume(
                job=job,
                candidate_name=candidate_name,
                file_name=safe_basename[:255],
                file_type=ext,
                file_hash=file_hash,
                source=source,
                source_detail=source_detail,
                screening_status='processing',
            )
            resume.file.save(safe_basename, file, save=True)
            if not queue_screening(resume.id):
                broker_down += 1
                continue
            queued += 1

        if queued:
            messages.success(request, f'{queued} resume{"s" if queued != 1 else ""} uploaded. AI screening is running in the background.')
        if broker_down:
            messages.error(request, f'{broker_down} resume{"s" if broker_down != 1 else ""} saved but could not be queued for screening. Refresh and use "Run AI Screening" to retry.')
        for msg in skipped:
            messages.warning(request, msg)

        return redirect('core:job_detail', slug=job_slug)

    return render(request, 'core/resume_bulk_form.html', {'job': job, 'source_choices': sources.RECRUITER_CHOICES})


@perm_required("candidates.edit")
def resume_rescreen(request, uuid):
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)

    if request.method != 'POST':
        return redirect('core:resume_detail', uuid=uuid)

    from apps.core.services.screening_queue import STALE_AFTER, queue_screening, stale_filter

    # When the button is clicked via HTMX (the app is hx-boosted) we swap the
    # status region in place and DON'T redirect. A redirect back to this same
    # detail URL would make HTMX push a duplicate history entry every click,
    # forcing the user to press Back many times to reach the pipeline.
    is_htmx = bool(request.headers.get('HX-Request'))

    def _status_fragment():
        resume.refresh_from_db()
        return render(request, 'core/partials/resume_status.html', {'resume': resume, 'oob': True})

    # Atomic update prevents duplicate tasks from concurrent clicks. A row left
    # 'processing' long after its task should have ended can be claimed too, or
    # a lost task would lock the candidate out of screening for good.
    # A 'pending' row is waiting for a Celery retry and is only claimed once
    # that retry is long overdue, or the button would screen it twice.
    updated = Resume.objects.filter(
        Q(screening_status__in=['completed', 'failed', 'needs_review']) | stale_filter()
        | Q(screening_status='pending', updated_at__lt=timezone.now() - STALE_AFTER),
        uuid=uuid,
    ).update(screening_status='processing', updated_at=timezone.now())

    if not updated:
        if is_htmx:
            # Already running — just reflect current state in place, no toast.
            return _status_fragment()
        messages.info(request, 'Screening is already in progress. Please wait for it to complete.')
        return redirect('core:resume_detail', uuid=uuid)

    queue_screening(resume.id)

    if is_htmx:
        return _status_fragment()
    messages.success(request, 'AI screening queued! Results will appear shortly.')
    return redirect('core:resume_detail', uuid=uuid)


# Public candidate (careers) pages — NO login required.
# Candidates browse open jobs and submit their resume; they never see results.

def careers_list(request):
    """Public list of open (active) jobs candidates can apply to.

    Supports live (HTMX) search: typing in the search box fires a debounced
    request that swaps the results grid and the typeahead suggestions.
    """
    from django.core.paginator import Paginator

    # Past its closing date a job is over even before the nightly task closes it.
    jobs_qs = Job.objects.filter(status='active').exclude(
        closing_date__lt=timezone.localdate()).order_by('-created_at')

    search_query = request.GET.get('q', '').strip()
    if search_query:
        jobs_qs = jobs_qs.filter(
            Q(title__icontains=search_query) | Q(description__icontains=search_query)
        )

    # Typeahead suggestions (only while searching); same match as the grid.
    suggestions = list(jobs_qs[:6]) if search_query else []

    # Paginate so a public, unauthenticated page never loads every active job
    # (and its full description) into memory on each request.
    page_obj = Paginator(jobs_qs, 12).get_page(request.GET.get('page', 1))

    import json
    from django.utils.safestring import mark_safe
    employment_type_map = {
        'full_time': 'FULL_TIME', 'part_time': 'PART_TIME',
        'contract': 'CONTRACTOR', 'freelance': 'OTHER', 'internship': 'INTERN',
    }
    jsonld_items = []
    base = request.build_absolute_uri('/')[:-1]
    for job in page_obj:
        item = {
            '@context': 'https://schema.org/',
            '@type': 'JobPosting',
            'title': job.title,
            'description': job.description or job.title,
            'datePosted': (job.posted_date or job.created_at.date()).isoformat(),
            'hiringOrganization': {
                '@type': 'Organization',
                'name': 'SSLWIRELESS',
            },
            'jobLocation': {
                '@type': 'Place',
                'address': {
                    '@type': 'PostalAddress',
                    'addressLocality': job.location or 'Dhaka',
                    'addressCountry': 'BD',
                },
            },
        }
        if job.closing_date:
            item['validThrough'] = job.closing_date.isoformat()
        if job.employment_type:
            item['employmentType'] = employment_type_map.get(job.employment_type, 'OTHER')
        if getattr(job, 'location_type', None) in ('remote', 'hybrid'):
            item['jobLocationType'] = 'TELECOMMUTE'
        if job.slug:
            item['url'] = f'{base}/careers/{job.slug}/'
        jsonld_items.append(item)

    context = {
        'jobs': page_obj,
        'page_obj': page_obj,
        'search_query': search_query,
        'suggestions': suggestions,
        'jsonld': mark_safe(json.dumps(jsonld_items, ensure_ascii=False).replace('</', '<\\/')) if jsonld_items else '',
    }

    if request.headers.get('HX-Request') and not request.headers.get('HX-Boosted'):
        return render(request, 'careers/_search_response.html', context)

    response = render(request, 'careers/job_list.html', context)
    sources.remember(response, sources.from_query(request))
    return response


# Bangladeshi mobile carriers put many subscribers behind one address, so a
# per-address limit alone would lock out real applicants on launch day. Each
# applicant (address + email) gets a few tries; the address as a whole a lot.
@ratelimit(key=lambda group, request: (f"{client_ip(request)}:{request.resolver_match.kwargs.get('slug', '')}:"
                                       f"{(request.POST.get('email') or '').strip().lower()}"),
           rate='10/h', method='POST', block=True)
@ratelimit(key=lambda group, request: f"{client_ip(request)}:{request.resolver_match.kwargs.get('slug', '')}",
           rate='300/h', method='POST', block=True)
# And across every job: each application costs a screening call to the AI.
@ratelimit(key=lambda group, request: f"apply-any:{client_ip(request)}", rate='120/h', method='POST', block=True)
def careers_apply(request, slug):
    """Redirect candidates to the portal to apply. Closed jobs show read-only."""
    job = get_object_or_404(Job, slug=slug, status__in=('active', 'closed'))

    from django.utils import timezone as tz
    applications_open = job.status == 'active' and (
        not job.closing_date or tz.localdate() <= job.closing_date
    )

    if not applications_open:
        other_jobs = list(
            Job.objects.filter(status='active')
            .filter(Q(closing_date__isnull=True) | Q(closing_date__gte=tz.localdate()))
            .exclude(pk=job.pk)
            .order_by('-created_at')[:4]
        )
        import json as _json
        from django.utils.safestring import mark_safe as _safe
        job_jsonld = {
            '@context': 'https://schema.org/',
            '@type': 'JobPosting',
            'title': job.title,
            'description': job.description or job.title,
            'datePosted': (job.posted_date or job.created_at.date()).isoformat(),
            'hiringOrganization': {'@type': 'Organization', 'name': 'SSLWIRELESS'},
            'jobLocation': {'@type': 'Place', 'address': {
                '@type': 'PostalAddress',
                'addressLocality': job.location or 'Dhaka', 'addressCountry': 'BD'}},
        }
        if job.closing_date:
            job_jsonld['validThrough'] = job.closing_date.isoformat()
        return render(request, 'careers/apply.html', {
            'job': job,
            'applications_open': False,
            'other_jobs': other_jobs,
            'jsonld': _safe(_json.dumps(job_jsonld, ensure_ascii=False).replace('</', '<\\/')),
        })

    portal_apply_url = reverse('candidate_portal:apply', kwargs={'slug': slug})
    return redirect(f"{reverse('candidate_portal:login')}?next={portal_apply_url}")


def careers_thanks(request, slug):
    """Confirmation shown after a candidate submits an application."""
    # Only jobs the public could have applied to: a draft's title stays private.
    job = get_object_or_404(Job, slug=slug, status__in=('active', 'closed'))
    return render(request, 'careers/thanks.html', {'job': job})


def _superuser_required(view_fn):
    """Decorator: must be logged in AND superuser."""
    @login_required
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            messages.error(request, "You don't have permission to access user management.")
            return redirect('core:dashboard')
        return view_fn(request, *args, **kwargs)
    wrapped.__name__ = view_fn.__name__
    return wrapped


@perm_required('users.view')
def user_list(request):
    from django.core.paginator import Paginator

    SORT_MAP = {
        'username': ['username'],
        'email': ['email'],
        'role': ['-is_superuser', '-is_staff'],
        'status': ['-is_active'],
        'last_login': ['-last_login'],
    }
    sort = request.GET.get('sort', '')
    direction = request.GET.get('dir', 'asc')

    if sort in SORT_MAP:
        ordering = SORT_MAP[sort]
        if direction == 'desc':
            ordering = [
                f[1:] if f.startswith('-') else f'-{f}'
                for f in ordering
            ]
        users = User.objects.order_by(*ordering)
    else:
        users = User.objects.order_by('-is_superuser', '-is_active', 'username')

    per_page = request.GET.get('per_page', '10')
    try:
        per_page = max(1, min(int(per_page), 100))
    except (ValueError, TypeError):
        per_page = 10

    page_obj = Paginator(users, per_page).get_page(request.GET.get('page', 1))

    return render(request, 'users/user_list.html', {
        'users': page_obj,
        'page_obj': page_obj,
        'current_sort': sort,
        'current_dir': direction,
        'per_page': per_page,
    })


@perm_required('users.add')
def user_create(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        names_ok = _validate_user_name_fields(request)
        email = request.POST.get('email', '').strip()
        if email and User.objects.filter(email__iexact=email).exists():
            messages.error(request, 'A user with this email address already exists.')
            names_ok = False
        if form.is_valid() and names_ok:
            user = form.save(commit=False)
            user.is_staff = request.POST.get('is_staff') == 'on'
            user.is_superuser = request.POST.get('is_superuser') == 'on'
            user.email = email
            user.first_name = clean_person_text(request.POST.get('first_name', ''))
            user.last_name = clean_person_text(request.POST.get('last_name', ''))
            user.save()
            messages.success(request, f'User "{user.username}" created successfully.')
            return redirect('core:user_list')
        elif not form.is_valid():
            form_errors_to_messages(request, form)
    else:
        form = UserCreationForm()
    return render(request, 'users/user_form.html', {'form': form, 'action': 'Create'})


@perm_required('users.edit')
def user_edit(request, pk):
    from .forms import UserEditForm
    target = get_object_or_404(User, pk=pk)
    form = UserEditForm(request.POST or None, instance=target)
    if request.method == 'POST':
        was_superuser = target.is_superuser
        if form.is_valid():
            losing_admin = was_superuser and not form.cleaned_data['is_superuser']
            if losing_admin and target.pk == request.user.pk:
                messages.error(request, 'You cannot remove your own superuser access.')
            elif losing_admin and not User.objects.filter(is_superuser=True, is_active=True).exclude(
                    pk=target.pk).exists():
                messages.error(request, 'This is the last active superuser. Make someone else a superuser first.')
            else:
                form.save()
                messages.success(request, f'"{target.username}" updated.')
                return redirect('core:user_list')
        else:
            form_errors_to_messages(request, form)
    return render(request, 'users/user_edit.html', {'form': form, 'target': target})


@perm_required('users.edit')
def user_change_password(request, pk):
    target = get_object_or_404(User, pk=pk)
    if request.method == 'POST':
        form = SetPasswordForm(target, request.POST)
        if form.is_valid():
            form.save()
            if target.pk == request.user.pk:
                # Changing your own password must not sign you out.
                from django.contrib.auth import update_session_auth_hash
                update_session_auth_hash(request, target)
            messages.success(request, f'Password for "{target.username}" changed successfully.')
            return redirect('core:user_list')
        else:
            form_errors_to_messages(request, form)
    else:
        form = SetPasswordForm(target)
    return render(request, 'users/user_password.html', {'form': form, 'target': target})


@perm_required('users.edit')
def user_toggle_active(request, pk):
    if request.method == 'POST':
        target = get_object_or_404(User, pk=pk)
        if target == request.user:
            messages.error(request, 'You cannot deactivate your own account.')
        else:
            target.is_active = not target.is_active
            target.save()
            state = 'activated' if target.is_active else 'deactivated'
            messages.success(request, f'User "{target.username}" has been {state}.')
    return redirect('core:user_list')


@perm_required("candidates.edit")
def resume_note_add(request, uuid):
    resume = get_object_or_404(Resume, uuid=uuid)
    if request.method == 'POST':
        text = request.POST.get('text', '').strip()
        if text:
            from .models import ResumeNote
            ResumeNote.objects.create(resume=resume, author=request.user, text=text)
            messages.success(request, 'Note added.')
        else:
            messages.error(request, 'Note cannot be empty.')
    return redirect('core:resume_detail', uuid=uuid)


@perm_required("candidates.edit")
def resume_note_delete(request, uuid, note_id):
    resume = get_object_or_404(Resume, uuid=uuid)
    from .models import ResumeNote
    note = get_object_or_404(ResumeNote, pk=note_id, resume=resume)
    if request.method == 'POST':
        if note.author_id != request.user.pk and not request.user.is_superuser:
            messages.error(request, 'Only the author or a superuser can delete this note.')
        else:
            note.delete()
            messages.success(request, 'Note deleted.')
    return redirect('core:resume_detail', uuid=uuid)


@perm_required("candidates.edit")
@require_POST
def resume_status_update(request, uuid):
    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    is_htmx = request.headers.get('HX-Request') == 'true'
    new_status = request.POST.get('recruiter_status', '').strip()
    valid = {c[0] for c in Resume.RECRUITER_STATUS_CHOICES}

    if new_status not in valid:
        # A value outside the declared choices can only come from a tampered
        # request. Reject with 400 and persist nothing — htmx not swapping on
        # the error keeps the cell on its previous value.
        if is_htmx:
            return HttpResponseBadRequest('Invalid status.')
        messages.error(request, 'Invalid status.')
        return redirect('core:resume_detail', uuid=uuid)

    # The rules, the history and whatever the new status sends (assessment
    # link on Assessment / Test, information form on Selected) live in one place.
    from apps.core.status import StatusError, change_status
    try:
        notes = change_status(resume, new_status, user=request.user)
        refused = None
    except StatusError as exc:
        notes, refused = [], str(exc)
        resume.refresh_from_db(fields=['recruiter_status'])
    invite_note = notes[-1] if notes else None
    if refused:
        invite_note = ('error', refused)
    elif any(level == 'error' for level, _ in notes):
        invite_note = next(n for n in notes if n[0] == 'error')

    if is_htmx:
        # 'card' (candidate detail page) swaps the control in place; 'cell'
        # (pipeline table) swaps the whole <td>. Both re-render the same shared
        # control partial, so the two pages cannot drift apart.
        status_context = request.POST.get('context', 'cell')
        template = (
            'core/partials/recruiter_status_control.html'
            if status_context == 'card'
            else 'core/partials/recruiter_status_cell.html'
        )
        response = render(
            request, template, {'resume': resume, 'status_context': status_context}
        )
        # Announce the change so anything whose state depends on the status can
        # re-render itself -- the candidate page's form cards listen for this.
        triggers = {'recruiter-status-changed': {'status': resume.recruiter_status}}
        if invite_note:
            # A fragment swap never includes #dj-messages, so a Django flash here
            # would be invisible now and then pop up on the next full page load.
            # Send it as an htmx trigger instead (see base.html).
            level, text = invite_note
            triggers['toast'] = {'level': level, 'text': text}
        response['HX-Trigger'] = json.dumps(triggers)
        return response

    if invite_note:
        level, text = invite_note
        (messages.error if level == 'error' else messages.success)(request, text)

    if not refused:
        messages.success(request, f'Status updated to "{resume.get_recruiter_status_display()}".')
    return redirect('core:resume_detail', uuid=uuid)


@perm_required("candidates.edit")
@require_POST
def resume_bulk_status_update(request, slug):
    job = get_object_or_404(Job, slug=slug)
    uuids_raw = request.POST.getlist('uuids')
    new_status = request.POST.get('new_status', '').strip()
    valid = {c[0] for c in Resume.RECRUITER_STATUS_CHOICES}

    if new_status not in valid:
        return JsonResponse({'ok': False, 'message': 'Invalid status.'}, status=400)

    if not uuids_raw:
        return JsonResponse({'ok': False, 'message': 'No candidates selected.'}, status=400)

    parsed = []
    for raw in uuids_raw[:200]:
        try:
            parsed.append(uuid.UUID(str(raw)))
        except (ValueError, AttributeError):
            pass

    resumes = list(
        Resume.objects.filter(uuid__in=parsed, job=job, is_deleted=False)
        .select_related('job')
    )

    from apps.core.status import StatusError, change_status

    ok_count = 0
    errors = []
    for resume in resumes:
        try:
            change_status(resume, new_status, user=request.user)
            ok_count += 1
        except StatusError as exc:
            errors.append(f'{resume.candidate_name}: {exc}')

    label = dict(Resume.RECRUITER_STATUS_CHOICES).get(new_status, new_status)
    parts = [f'{ok_count} candidate{"s" if ok_count != 1 else ""} moved to "{label}".']
    if errors:
        parts.append(f'{len(errors)} failed: {"; ".join(errors[:5])}')

    return JsonResponse({'ok': True, 'message': ' '.join(parts), 'updated': ok_count, 'failed': len(errors)})


@perm_required("talent_pool.view")
def talent_pool(request):
    from django.core.paginator import Paginator
    resumes_qs = (
        Resume.objects
        .filter(recommendation='talent_pool', is_deleted=False)
        .select_related('job')
        .defer(*HEAVY_RESUME_FIELDS)
        .order_by('-final_score', '-created_at')
    )
    search_q = request.GET.get('q', '').strip()
    if search_q:
        resumes_qs = resumes_qs.filter(
            Q(candidate_name__icontains=search_q) |
            Q(job__title__icontains=search_q) |
            Q(email__icontains=search_q)
        )
    page_obj = Paginator(resumes_qs, 20).get_page(request.GET.get('page', 1))
    return render(request, 'core/talent_pool.html', {
        'resumes': page_obj,
        'page_obj': page_obj,
        'search_q': search_q,
        'total': page_obj.paginator.count,
    })


def _failed_resumes_queryset():
    """Resumes whose AI screening did not complete (live jobs only)."""
    return (
        Resume.objects
        .filter(screening_status='failed', is_deleted=False, job__is_deleted=False)
        .select_related('job')
        .defer(*[f for f in HEAVY_RESUME_FIELDS if f != 'reasoning'])
        .order_by('-created_at')
    )


def _needs_review_resumes_queryset():
    """Resumes the AI parked for a human because the job family was uncertain."""
    return (
        Resume.objects
        .filter(screening_status='needs_review', is_deleted=False, job__is_deleted=False)
        .select_related('job')
        .defer(*[f for f in HEAVY_RESUME_FIELDS if f != 'reasoning'])
        .order_by('-created_at')
    )


@perm_required("candidates.view")
def needs_review_list(request):
    from django.core.paginator import Paginator
    resumes_qs = _needs_review_resumes_queryset()
    search_q = request.GET.get('q', '').strip()
    if search_q:
        resumes_qs = resumes_qs.filter(
            Q(candidate_name__icontains=search_q) |
            Q(job__title__icontains=search_q) |
            Q(email__icontains=search_q)
        )
    page_obj = Paginator(resumes_qs, 20).get_page(request.GET.get('page', 1))
    return render(request, 'core/needs_review.html', {
        'page_obj': page_obj,
        'search_q': search_q,
        'total': page_obj.paginator.count,
    })


@perm_required("candidates.view")
def screening_failed_list(request):
    from django.core.paginator import Paginator
    resumes_qs = _failed_resumes_queryset()
    search_q = request.GET.get('q', '').strip()
    if search_q:
        resumes_qs = resumes_qs.filter(
            Q(candidate_name__icontains=search_q) |
            Q(job__title__icontains=search_q) |
            Q(email__icontains=search_q)
        )
    page_obj = Paginator(resumes_qs, 20).get_page(request.GET.get('page', 1))
    return render(request, 'core/screening_failed.html', {
        'page_obj': page_obj,
        'search_q': search_q,
        'total': page_obj.paginator.count,
    })


@perm_required("candidates.edit")
def screening_rescreen_bulk(request):
    """Re-queue AI screening for all failed resumes, or a selected subset."""
    if request.method != 'POST':
        return redirect('core:screening_failed')

    from apps.core.services.screening_queue import queue_screening

    scope = request.POST.get('scope', 'selected')
    if scope == 'all':
        targets = _failed_resumes_queryset()
    else:
        import uuid as _uuid
        uuids = []
        for raw in request.POST.getlist('uuids'):
            try:
                uuids.append(_uuid.UUID(str(raw)))
            except (ValueError, AttributeError, TypeError):
                continue
        if not uuids:
            messages.warning(request, 'Select at least one candidate to re-screen.')
            return redirect('core:screening_failed')
        targets = _failed_resumes_queryset().filter(uuid__in=uuids)

    ids = list(targets.values_list('id', flat=True))
    if not ids:
        messages.info(request, 'Nothing to re-screen.')
        return redirect('core:screening_failed')

    # Claimed one row at a time, and only the rows this request claimed are
    # queued: two clicks at once would otherwise both dispatch every résumé.
    claimed = [rid for rid in ids if Resume.objects.filter(
        id=rid, screening_status='failed').update(
            screening_status='processing', updated_at=timezone.now())]
    for rid in claimed:
        queue_screening(rid)

    n = len(claimed)
    if not n:
        messages.info(request, 'Those candidates are already being re-screened.')
        return redirect('core:screening_failed')
    messages.success(
        request,
        f'AI screening re-queued for {n} candidate{"s" if n != 1 else ""}. Results will appear shortly.',
    )
    return redirect('core:screening_failed')


@perm_required("candidates.export")
def job_export_csv(request, slug):
    import csv

    job = get_object_or_404(Job, slug=slug)
    from .models import log_audit
    log_audit(job=job, user=request.user, action='export', detail='CSV export', request=request)
    # Only the exported columns, streamed in chunks: 10,000 full rows (CV text
    # included) cached in memory for the length of the download is what this avoids.
    resumes = (
        Resume.objects
        .filter(job=job, is_deleted=False)
        .only('candidate_name', 'email', 'phone', 'tier', 'recommendation', 'recruiter_status',
              'final_score', 'skills_score', 'experience_score', 'education_score',
              'certification_score', 'achievement_score', 'experience_years', 'verification_score',
              'screening_status', 'score_manually_edited', 'created_at', 'source', 'source_detail')
        .order_by('-final_score', '-created_at')
    )

    def cell(value):
        # A spreadsheet runs a cell that starts with = + - @ as a formula. Names
        # and contact details come from candidates and the model, so they are
        # quoted rather than trusted.
        text = '' if value is None else str(value)
        return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text

    def rows():
        header = [
            'Candidate Name', 'Email', 'Phone', 'Tier', 'AI Recommendation',
            'Recruiter Status', 'Final Score', 'Skills Score', 'Experience Score',
            'Education Score', 'Certification Score', 'Achievement Score',
            'Experience Years', 'Verification Score', 'Screening Status',
            'Manually Edited', 'Applied On', 'Source',
        ]
        yield header
        for r in resumes.iterator(chunk_size=2000):
            yield [
                cell(r.candidate_name),
                cell(r.email),
                cell(r.phone),
                r.get_tier_display(),
                r.get_recommendation_display() if r.recommendation else '',
                r.get_recruiter_status_display() if r.recruiter_status else '',
                r.final_score if r.final_score is not None else '',
                r.skills_score if r.skills_score is not None else '',
                r.experience_score if r.experience_score is not None else '',
                r.education_score if r.education_score is not None else '',
                r.certification_score if r.certification_score is not None else '',
                r.achievement_score if r.achievement_score is not None else '',
                r.experience_years if r.experience_years is not None else '',
                r.verification_score if r.verification_score is not None else '',
                r.get_screening_status_display(),
                'Yes' if r.score_manually_edited else 'No',
                timezone.localtime(r.created_at).strftime('%Y-%m-%d'),
                cell(r.source_label),
            ]

    class Echo:
        def write(self, value):
            return value

    writer = csv.writer(Echo())
    response = StreamingHttpResponse(
        (writer.writerow(row) for row in rows()),
        content_type='text/csv',
    )
    safe_title = re.sub(r'[^\w\-]', '_', job.title)[:50]
    response['Content-Disposition'] = f'attachment; filename="{safe_title}_candidates.csv"'
    return response


@perm_required("candidates.export")
def job_ranking_xlsx(request, slug):
    """The master ranking sheet for the job, as Excel."""
    from django.http import HttpResponse
    from .ranking_export import build_workbook

    job = get_object_or_404(Job, slug=slug)
    logger.info('media.ranking_export user=%s job=%s', request.user.pk, job.pk)
    response = HttpResponse(
        build_workbook(job),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    safe_title = re.sub(r'[^\w\-]', '_', job.title)[:50]
    response['Content-Disposition'] = (
        f'attachment; filename="{safe_title}_ranking_{timezone.localdate():%Y-%m-%d}.xlsx"')
    return response


@perm_required("candidates.export")
def download_resumes_zip(request, slug):
    """
    Stream all (or filtered) resume files for a job as a ZIP.
    Memory-safe: streams chunks instead of building the full ZIP in RAM.

    Query param 'filter':
      - 'all' (default): every resume with a file
      - 'shortlisted': interview + talent_pool only
      - 'interview': interview only
      - 'talent_pool': talent_pool only
      - 'reject': rejected only
    """
    job = get_object_or_404(Job, slug=slug)

    filter_type = request.GET.get('filter', 'all')
    if filter_type not in ('all', 'shortlisted', 'interview', 'talent_pool', 'reject'):
        filter_type = 'all'
    logger.info('media.zip_export user=%s job=%s filter=%s', request.user.pk, job.pk, filter_type)

    resumes = (
        Resume.objects
        .filter(job=job, is_deleted=False)
        .exclude(file='')
        .exclude(file__isnull=True)
        .only('file', 'file_name', 'candidate_name', 'final_score', 'tier', 'recommendation')
        .order_by('-final_score')
    )

    if filter_type == 'shortlisted':
        resumes = resumes.filter(recommendation__in=['interview', 'talent_pool'])
    elif filter_type == 'interview':
        resumes = resumes.filter(recommendation='interview')
    elif filter_type == 'talent_pool':
        resumes = resumes.filter(recommendation='talent_pool')
    elif filter_type == 'reject':
        resumes = resumes.filter(recommendation='reject')

    resumes = list(resumes)

    if not resumes:
        messages.warning(request, 'No resume files found for this selection.')
        return redirect('core:job_detail', slug=slug)

    logger.info(
        "Streaming %d CVs for job %s (filter=%s)",
        len(resumes), job.slug, filter_type,
    )

    zs = ZipStream(sized=True)

    summary_lines = [
        f"Job: {job.title}",
        f"Filter: {filter_type}",
        f"Total candidates: {len(resumes)}",
        "",
        f"{'Rank':<6}{'Name':<30}{'Score':<8}{'Tier':<8}{'Decision':<14}",
        "-" * 66,
    ]

    included_count = 0
    for index, resume in enumerate(resumes, start=1):
        file_path = resume.file.path if resume.file else None

        # Skip files missing from disk (DB record exists but file gone)
        if not file_path or not os.path.exists(file_path):
            logger.warning("Resume %s file missing on disk: %s", resume.pk, file_path)
            continue

        name = resume.candidate_name or f'Candidate_{resume.pk}'
        clean_name = slugify(name).replace('-', '_') or f'candidate_{resume.pk}'
        decision = (resume.recommendation or 'pending').replace('_', '')
        score = int(resume.final_score) if resume.final_score is not None else 0
        ext = os.path.splitext(file_path)[1] or '.pdf'

        # e.g. Interview_01_Sourab_Hossain_86.pdf
        arcname = f"{decision.title()}_{index:02d}_{clean_name}_{score}{ext}"

        zs.add_path(file_path, arcname=arcname)
        included_count += 1

        summary_lines.append(
            f"{index:<6}{name[:28]:<30}{score:<8}"
            f"{(resume.tier or '-'):<8}{(resume.recommendation or '-'):<14}"
        )

    if not included_count:
        messages.warning(request, 'No resume files found for this selection.')
        return redirect('core:job_detail', slug=slug)

    summary_text = "\n".join(summary_lines).encode('utf-8')
    zs.add(summary_text, arcname="_summary.txt")

    job_slug = slugify(job.title)[:50] or 'job'
    suffix = '' if filter_type == 'all' else f'_{filter_type}'
    zip_filename = f"{job_slug}{suffix}_resumes.zip"

    response = StreamingHttpResponse(zs, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{zip_filename}"'
    response['Content-Length'] = len(zs)
    return response


@perm_required("candidates.export")
def resume_pdf_report(request, uuid):
    import io
    from xml.sax.saxutils import escape as xml_escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    resume = get_object_or_404(Resume.objects.select_related('job'), uuid=uuid)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm,
                            topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('Title2', parent=styles['Title'], fontSize=16, spaceAfter=12)
    heading_style = ParagraphStyle('H2', parent=styles['Heading2'], fontSize=12, spaceAfter=6,
                                   textColor=colors.HexColor('#4F46E5'))
    elements = []

    elements.append(Paragraph(f'Candidate Report — {xml_escape(resume.candidate_name or "")}', title_style))
    elements.append(Paragraph(xml_escape(resume.job.title), styles['Heading3']))
    elements.append(Spacer(1, 0.5 * cm))

    info_data = [
        ['Name', resume.candidate_name or '-'],
        ['Email', resume.email or '-'],
        ['Phone', resume.phone or '-'],
        ['Applied', resume.created_at.strftime('%B %d, %Y') if resume.created_at else '-'],
        ['Status', resume.get_recruiter_status_display()],
        ['Score', f'{resume.final_score}/100' if resume.final_score is not None else '-'],
        ['Tier', (resume.tier or '-').title()],
        ['Recommendation', (resume.recommendation or '-').replace('_', ' ').title()],
    ]
    info_table = Table(info_data, colWidths=[4 * cm, 12 * cm])
    info_table.setStyle(TableStyle([
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LINEBELOW', (0, -1), (-1, -1), 0.5, colors.grey),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 0.5 * cm))

    if resume.reasoning:
        elements.append(Paragraph('AI Assessment', heading_style))
        for line in (resume.reasoning or '').split('\n'):
            if line.strip():
                elements.append(Paragraph(xml_escape(line.strip()), styles['Normal']))
        elements.append(Spacer(1, 0.3 * cm))

    history = list(resume.status_changes.order_by('created_at'))
    if history:
        elements.append(Paragraph('Status History', heading_style))
        status_labels = dict(Resume.RECRUITER_STATUS_CHOICES)
        h_data = [['Date', 'Status']]
        for sc in history:
            h_data.append([
                sc.created_at.strftime('%b %d, %Y %I:%M %p'),
                status_labels.get(sc.to_status, sc.to_status),
            ])
        h_table = Table(h_data, colWidths=[5 * cm, 11 * cm])
        h_table.setStyle(TableStyle([
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 9),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LINEBELOW', (0, 0), (-1, 0), 0.5, colors.black),
            ('LINEBELOW', (0, -1), (-1, -1), 0.5, colors.grey),
        ]))
        elements.append(h_table)

    doc.build(elements)
    buf.seek(0)
    name_slug = slugify(resume.candidate_name or 'candidate')[:40]
    response = HttpResponse(buf.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="report_{name_slug}.pdf"'
    return response


@perm_required("templates.view")
def email_template_list(request):
    from .models import EmailTemplate
    templates = EmailTemplate.objects.all()
    return render(request, 'core/email_templates.html', {'templates': templates})


@perm_required("templates.add")
def email_template_create(request):
    from .models import EmailTemplate
    if request.method == 'POST':
        category = request.POST.get('category', 'general')
        if category not in dict(EmailTemplate.CATEGORY_CHOICES):
            category = 'general'
        EmailTemplate.objects.create(
            name=request.POST.get('name', '').strip()[:100],
            category=category,
            subject=request.POST.get('subject', '').strip()[:255],
            body_html=request.POST.get('body_html', ''),
            body_text=request.POST.get('body_text', ''),
            created_by=request.user,
        )
        return redirect('core:email_template_list')
    return render(request, 'core/email_template_form.html', {
        'categories': EmailTemplate.CATEGORY_CHOICES,
    })


@perm_required("templates.edit")
def email_template_edit(request, pk):
    from .models import EmailTemplate
    tpl = get_object_or_404(EmailTemplate, pk=pk)
    if request.method == 'POST':
        tpl.name = request.POST.get('name', '').strip()[:100]
        category = request.POST.get('category', 'general')
        tpl.category = category if category in dict(EmailTemplate.CATEGORY_CHOICES) else 'general'
        tpl.subject = request.POST.get('subject', '').strip()[:255]
        tpl.body_html = request.POST.get('body_html', '')
        tpl.body_text = request.POST.get('body_text', '')
        tpl.save()
        return redirect('core:email_template_list')
    return render(request, 'core/email_template_form.html', {
        'tpl': tpl,
        'categories': EmailTemplate.CATEGORY_CHOICES,
    })


@perm_required('templates.delete')
@require_POST
def email_template_delete(request, pk):
    from .models import EmailTemplate
    EmailTemplate.objects.filter(pk=pk).delete()
    return redirect('core:email_template_list')


@perm_required("workflows.view")
def workflow_rule_list(request):
    from .models import WorkflowRule
    rules = WorkflowRule.objects.select_related('job', 'created_by').all()
    return render(request, 'core/workflow_rules.html', {
        'rules': rules,
        'trigger_choices': WorkflowRule.TRIGGER_CHOICES,
        'action_choices': WorkflowRule.ACTION_CHOICES,
        'status_choices': Resume.RECRUITER_STATUS_CHOICES,
        'jobs': Job.objects.filter(is_deleted=False).order_by('title'),
    })


@perm_required('workflows.add')
@require_POST
def workflow_rule_create(request):
    from .models import WorkflowRule
    job_raw = request.POST.get('job')
    job_id = None
    if job_raw:
        try:
            job_id = int(job_raw)
            Job.objects.filter(pk=job_id).get()
        except (ValueError, Job.DoesNotExist):
            messages.error(request, 'Invalid job selected.')
            return redirect('core:workflow_rule_list')
    trigger = request.POST.get('trigger', 'status_enter')
    if trigger not in dict(WorkflowRule.TRIGGER_CHOICES):
        trigger = 'status_enter'
    action = request.POST.get('action', 'add_note')
    if action not in dict(WorkflowRule.ACTION_CHOICES):
        action = 'add_note'
    WorkflowRule.objects.create(
        name=request.POST.get('name', 'New Rule')[:100],
        job_id=job_id,
        trigger=trigger,
        trigger_value=request.POST.get('trigger_value', '')[:100],
        action=action,
        action_value=request.POST.get('action_value', '')[:200],
        is_active=True,
        created_by=request.user,
    )
    messages.success(request, 'Workflow rule created.')
    return redirect('core:workflow_rule_list')


@perm_required('workflows.edit')
@require_POST
def workflow_rule_toggle(request, pk):
    from .models import WorkflowRule
    WorkflowRule.objects.filter(pk=pk).update(
        is_active=Case(
            When(is_active=True, then=Value(False)),
            default=Value(True),
        )
    )
    return redirect('core:workflow_rule_list')


@perm_required('workflows.delete')
@require_POST
def workflow_rule_delete(request, pk):
    from .models import WorkflowRule
    WorkflowRule.objects.filter(pk=pk).delete()
    return redirect('core:workflow_rule_list')


from django.contrib.auth import views as auth_views  # noqa: E402


class ToastLoginView(auth_views.LoginView):

    template_name = 'auth/login.html'
    redirect_authenticated_user = True

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['TURNSTILE_SITEKEY'] = getattr(settings, 'TURNSTILE_SITEKEY', '')
        return ctx

    def post(self, request, *args, **kwargs):
        from turnstile.fields import TurnstileField
        field = TurnstileField()
        token = request.POST.get('cf-turnstile-response', '')
        try:
            field.validate(token)
        except Exception:
            messages.error(request, 'Please complete the security check.')
            return self.render_to_response(self.get_context_data())
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        if not self.request.POST.get('remember'):
            self.request.session.set_expiry(0)
        return response

    def form_invalid(self, form):
        form_errors_to_messages(self.request, form)
        return super().form_invalid(form)


# ── AI-drafted job descriptions ──────────────────────────────────────────
@perm_required("jobs.edit")
@require_POST
@ratelimit(key='user', rate='20/h', method='POST', block=False)
def job_description_draft(request):
    """Start one draft and hand back a token to poll.

    Rate-limited per user because every press is a paid model call, and the
    button is one click away from being held down. Handled here rather than
    with block=True: that raises PermissionDenied, which this project renders
    as a 403 HTML page -- and an HTML page is unreadable to the fetch() waiting
    on JSON, which would report it to the recruiter as a lost connection.
    """
    from apps.core.services import job_description
    from apps.core.tasks import draft_job_description_task

    if getattr(request, 'limited', False):
        logger.warning('job_description.rate_limited user=%s', request.user.pk)
        return JsonResponse(
            {'error': 'That is a lot of drafts in one hour. Try again later.'},
            status=429)

    title = (request.POST.get('title') or '').strip()
    if not title:
        return JsonResponse(
            {'error': 'Add the job title first, then generate.'}, status=400)

    # Blank means "match the title"; the service decides and reports back.
    archetype = (request.POST.get('archetype') or '').strip()

    token = uuid.uuid4().hex
    job_description.store_pending(token)
    draft_job_description_task.delay(
        token, title[:job_description.MAX_TITLE],
        (request.POST.get('brief') or '').strip()[:job_description.MAX_BRIEF],
        archetype)
    logger.info('job_description.requested user=%s title=%r archetype=%r',
                request.user.pk, title[:80], archetype or 'auto')
    return JsonResponse({'token': token}, status=202)


@perm_required("jobs.view")
def job_description_draft_status(request, token):
    """What the browser polls while the draft is being written."""
    from apps.core.services import job_description

    if not re.fullmatch(r'[0-9a-f]{32}', token or ''):
        raise Http404
    state = job_description.read_result(token)
    if state is None:
        # Either never issued, or it expired while the tab sat open.
        return JsonResponse(
            {'status': 'failed',
             'error': 'That draft expired. Press the button again.'})
    return JsonResponse(state)


def _mark_seen(resume):
    """Opening a candidate's page or their CV marks it reviewed; HR can still
    set it back to Not seen by hand."""
    if resume.seen_status != 'seen':
        resume.seen_status = 'seen'
        # Only this column, as in resume_seen_update.
        resume.save(update_fields=['seen_status', 'updated_at'])


@perm_required("candidates.edit")
@require_POST
def resume_seen_update(request, uuid):
    """Mark a CV reviewed, or back to not reviewed. Also sent by the table's
    View CV button, which opens the CV without leaving the list."""
    resume = get_object_or_404(Resume, uuid=uuid)
    new_status = request.POST.get('seen_status', '').strip()
    valid = {c[0] for c in Resume.SEEN_STATUS_CHOICES}

    if new_status not in valid:
        # Outside the declared choices can only come from a tampered request.
        # Persisting nothing leaves the cell on its previous value.
        if request.headers.get('HX-Request') == 'true':
            return HttpResponseBadRequest('Invalid status.')
        messages.error(request, 'Invalid status.')
        return redirect('core:resume_detail', uuid=uuid)

    resume.seen_status = new_status
    # Only this column: a colleague may be changing the recruiter status on the
    # same row, and a full write would put their change back.
    resume.save(update_fields=['seen_status', 'updated_at'])

    if request.headers.get('HX-Request') == 'true':
        return render(request, 'core/partials/seen_status_cell.html',
                      {'resume': resume})
    return redirect('core:resume_detail', uuid=uuid)


TALENT_MATCH_VIEWS = [
    ('suggested', 'Suggested'),
    ('lower', 'Lower scores'),
    ('pipeline', 'Added to pipeline'),
    ('dismissed', 'Dismissed'),
]


def _talent_match_view(raw):
    return raw if raw in dict(TALENT_MATCH_VIEWS) else 'suggested'


def _talent_match_redirect(job, view):
    from django.urls import reverse
    return redirect(f"{reverse('core:talent_matches', args=[job.slug])}?view={_talent_match_view(view)}")


@perm_required("jobs.view")
def talent_matches(request, slug):
    job = get_object_or_404(Job, slug=slug)
    view = _talent_match_view(request.GET.get('view'))
    threshold = settings.AI_SCREENING_CONFIG['MID_TIER_THRESHOLD']
    running_q = Q(status__in=[TalentMatch.PENDING, TalentMatch.PROCESSING])
    base = (TalentMatch.objects
            .filter(job=job, resume__is_deleted=False, resume__job__is_deleted=False)
            .select_related('resume__job', 'added_resume'))
    open_matches = base.filter(dismissed_at__isnull=True, added_resume__isnull=True)
    groups = {
        'suggested': open_matches.filter(running_q | Q(status=TalentMatch.COMPLETED, final_score__gte=threshold)),
        'lower': open_matches.filter(Q(status=TalentMatch.FAILED)
                                     | Q(status=TalentMatch.COMPLETED, final_score__lt=threshold)),
        'pipeline': base.filter(added_resume__isnull=False),
        'dismissed': base.filter(dismissed_at__isnull=False, added_resume__isnull=True),
    }
    context = {
        'job': job,
        'view': view,
        'views': [{'key': key, 'label': label, 'count': groups[key].count()} for key, label in TALENT_MATCH_VIEWS],
        'matches': list(groups[view]),
        'running': open_matches.filter(running_q).exists(),
        'threshold': threshold,
        'max_candidates': settings.TALENT_MATCH.get('MAX_CANDIDATES', 15),
        'max_age_days': settings.TALENT_MATCH.get('MAX_AGE_DAYS', 365),
        'any_matches': base.exists(),
    }
    if request.GET.get('partial'):
        return render(request, 'core/partials/talent_match_list.html', context)
    return render(request, 'core/talent_matches.html', context)


@perm_required("talent_pool.view")
@require_POST
@ratelimit(key='user', rate='10/h', method='POST', block=False)
def talent_match_refresh(request, slug):
    job = get_object_or_404(Job, slug=slug)
    if getattr(request, 'limited', False):
        messages.error(request, 'Too many refreshes. Try again in a little while.')
    elif not job.description:
        messages.error(request, 'Add a job description first, so past candidates can be matched against it.')
    elif talent_match.schedule(job, force=True):
        messages.success(request, 'Looking for past candidates who fit this job. Scores appear here as they finish.')
    return _talent_match_redirect(job, request.POST.get('view'))


@perm_required("candidates.add")
@require_POST
def talent_match_add(request, pk):
    match = get_object_or_404(TalentMatch.objects.select_related('job'), pk=pk, job__is_deleted=False)
    try:
        resume = talent_match.add_to_pipeline(match.pk, request.user)
    except talent_match.TalentMatchError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'{resume.candidate_name.title()} was added to the pipeline.')
    return _talent_match_redirect(match.job, request.POST.get('view'))


@perm_required("talent_pool.view")
@require_POST
def talent_match_dismiss(request, pk):
    match = get_object_or_404(TalentMatch.objects.select_related('job'), pk=pk, job__is_deleted=False)
    if match.added_resume_id:
        messages.error(request, 'This candidate is already in the pipeline.')
    else:
        talent_match.set_dismissed(match, request.user, request.POST.get('restore') != '1')
    return _talent_match_redirect(match.job, request.POST.get('view'))


