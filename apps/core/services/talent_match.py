import json
import logging
import os
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

POOL_RECOMMENDATIONS = ('talent_pool', 'interview')
EXCLUDED_STATUSES = ('hired', 'rejected', 'withdrawn')
RESULT_KEYS = (
    'candidate_name', 'candidate_email', 'candidate_phone', 'skills', 'education',
    'certifications', 'achievements', 'experience_years', 'matched_skills', 'missing_skills',
    'skill_score', 'experience_score', 'education_score', 'certification_score',
    'achievement_score', 'final_score', 'reasoning',
)


class TalentMatchError(Exception):
    pass


def _config():
    return getattr(settings, 'TALENT_MATCH', {})


def _norm(text) -> str:
    return re.sub(r'\s+', ' ', str(text or '').strip().lower())


def _skill_set(values) -> set:
    return {s for s in (_norm(v) for v in (values or []) if isinstance(v, str)) if len(s) >= 2}


def _mentions(text: str, term: str) -> bool:
    return re.search(r'(?<![\w+#])' + re.escape(term) + r'(?![\w+#])', text) is not None


def overlap_score(job, candidate_skills) -> float:
    skills = _skill_set(candidate_skills)
    if not skills:
        return 0.0
    required = _skill_set(job.required_skills)
    if required:
        hits = sum(1 for need in required
                   if need in skills or any(_mentions(need, s) or _mentions(s, need) for s in skills))
        return round(100.0 * hits / len(required), 1)
    text = _norm(f'{job.title}\n{job.description}')
    hits = sum(1 for s in skills if _mentions(text, s))
    return float(min(100, hits * 10))


def _person_key(resume) -> str:
    if resume.email:
        return 'e:' + resume.email.strip().lower()
    if resume.file_hash:
        return 'h:' + resume.file_hash
    return f'p:{resume.pk}'


def _already_applied(job):
    from apps.core.models import Resume
    rows = Resume.all_objects.filter(job=job).values_list('email', 'file_hash')
    emails = {e.strip().lower() for e, _ in rows if e}
    hashes = {h for _, h in rows if h}
    return emails, hashes


def shortlist(job, limit=None):
    from apps.core.models import Resume, TalentMatch
    cfg = _config()
    limit = limit or cfg.get('MAX_CANDIDATES', 15)
    cutoff = timezone.now() - timedelta(days=cfg.get('MAX_AGE_DAYS', 365))
    emails, hashes = _already_applied(job)
    known = {_person_key(r) for r in Resume.all_objects.filter(talent_matches__job=job)
             .only('id', 'email', 'file_hash')}
    pool = (
        Resume.objects
        .filter(screening_status='completed', recommendation__in=POOL_RECOMMENDATIONS,
                created_at__gte=cutoff)
        .exclude(job=job)
        .exclude(recruiter_status__in=EXCLUDED_STATUSES)
        .exclude(raw_text='')
        .only('id', 'email', 'file_hash', 'skills', 'matched_skills', 'final_score', 'created_at')
    )
    best = {}
    for resume in pool.iterator(chunk_size=500):
        if (resume.email or '').strip().lower() in emails or (resume.file_hash and resume.file_hash in hashes):
            continue
        score = overlap_score(job, list(resume.skills or []) + list(resume.matched_skills or []))
        if score <= 0:
            continue
        key = _person_key(resume)
        rank = (score, resume.final_score or 0, resume.created_at)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, resume)
    ranked = sorted(best.values(), key=lambda item: item[0], reverse=True)
    return [(resume, rank[0]) for rank, resume in ranked if _person_key(resume) not in known][:limit]


def _retryable(job):
    from apps.core.models import TalentMatch
    stale = Q(status__in=[TalentMatch.PENDING, TalentMatch.PROCESSING],
              updated_at__lt=timezone.now() - timedelta(minutes=30))
    return TalentMatch.objects.filter(Q(status=TalentMatch.FAILED) | stale, job=job,
                                      added_resume__isnull=True, dismissed_at__isnull=True,
                                      resume__is_deleted=False)


def has_work(job) -> bool:
    return bool(shortlist(job, limit=1)) or _retryable(job).exists()


def find_matches(job):
    from apps.core.models import TalentMatch
    created = []
    for resume, score in shortlist(job):
        match, made = TalentMatch.objects.get_or_create(job=job, resume=resume, defaults={'overlap': score})
        if made:
            created.append(match)
    retry = list(_retryable(job))
    TalentMatch.objects.filter(pk__in=[m.pk for m in retry]).update(
        status=TalentMatch.PENDING, error='', updated_at=timezone.now())
    return created + retry


def schedule(job, *, force=False) -> bool:
    from apps.core.models import TalentMatch
    from apps.core.tasks import find_talent_matches_task
    from apps.core.utils import queue_task
    if not job.description:
        return False
    if not force and (not _config().get('AUTO_ON_ACTIVATE', True)
                      or TalentMatch.objects.filter(job=job).exists()):
        return False
    transaction.on_commit(lambda: queue_task(find_talent_matches_task, job.pk))
    return True


def on_job_saved(job, was_active: bool) -> None:
    if job.status == 'active' and not was_active:
        schedule(job)


def _jsonable(result) -> dict:
    picked = {key: result.get(key) for key in RESULT_KEYS if key in result}
    return json.loads(json.dumps(picked, default=str))


def record_result(match, result) -> None:
    from apps.core.models import TalentMatch
    try:
        score = None if result.get('final_score') is None else float(result['final_score'])
    except (TypeError, ValueError):
        score = None
    if result.get('error'):
        match.status, match.error = TalentMatch.FAILED, str(result['error'])[:300]
    elif result.get('needs_review') or score is None:
        match.status = TalentMatch.FAILED
        match.error = (result.get('reasoning') or 'The job family could not be detected.')[:300]
    else:
        match.status = TalentMatch.COMPLETED
        match.error = ''
        match.final_score = round(max(0.0, min(100.0, score)))
        match.matched_skills = list(result.get('matched_skills') or [])
        match.missing_skills = list(result.get('missing_skills') or [])
        match.reasoning = result.get('reasoning') or ''
        match.result = _jsonable(result)
    match.save(update_fields=['status', 'error', 'final_score', 'matched_skills', 'missing_skills',
                              'reasoning', 'result', 'updated_at'])


def _copy_file(source, target) -> None:
    from django.core.files import File
    if not source.file:
        return
    try:
        with source.file.open('rb') as handle:
            target.file.save(os.path.basename(source.file.name), File(handle), save=False)
    except (FileNotFoundError, OSError):
        logger.warning('talent_match.file_missing resume=%s', source.pk)


@transaction.atomic
def _create_resume(match_id, user):
    from apps.core.models import Resume, TalentMatch
    match = TalentMatch.objects.select_for_update().select_related('job', 'resume__job').get(pk=match_id)
    if match.added_resume_id:
        return match, None
    if match.status != TalentMatch.COMPLETED:
        raise TalentMatchError('This candidate has not been matched yet.')
    job, earlier = match.job, match.resume
    if earlier.is_deleted or earlier.job.is_deleted:
        raise TalentMatchError('The earlier application has been deleted.')
    if job.status != 'active':
        raise TalentMatchError(f'This job is {job.get_status_display().lower()}, so it is not taking resumes.')
    same = Q(pk__in=[])
    if earlier.email:
        same |= Q(email__iexact=earlier.email)
    if earlier.file_hash:
        same |= Q(file_hash=earlier.file_hash)
    if Resume.objects.filter(job=job).filter(same).exists():
        raise TalentMatchError('This candidate is already in the pipeline for this job.')
    resume = Resume(
        job=job, candidate_name=earlier.candidate_name, email=earlier.email, phone=earlier.phone,
        file_name=earlier.file_name, file_type=earlier.file_type, file_hash=earlier.file_hash,
        raw_text=earlier.raw_text, extracted_links=earlier.extracted_links,
        source='talent_pool', source_detail=earlier.job.title[:100], screening_status='processing',
    )
    _copy_file(earlier, resume)
    resume.save()
    match.added_resume = resume
    match.added_by = user
    match.dismissed_at = None
    match.save(update_fields=['added_resume', 'added_by', 'dismissed_at', 'updated_at'])
    return match, resume


def add_to_pipeline(match_id, user):
    from apps.core.services.resume_service import ResumeService
    from apps.core.services.screening_queue import queue_screening
    match, resume = _create_resume(match_id, user)
    if resume is None:
        return match.added_resume
    try:
        ResumeService.apply_screening_result(resume, match.result)
    except Exception:
        logger.exception('talent_match.apply_failed match=%s resume=%s', match.pk, resume.pk)
        queue_screening(resume.pk)
    return resume


def set_dismissed(match, user, dismissed: bool) -> None:
    match.dismissed_at = timezone.now() if dismissed else None
    match.dismissed_by = user if dismissed else None
    match.save(update_fields=['dismissed_at', 'dismissed_by', 'updated_at'])


def summary(job) -> dict:
    from django.db.models import Count
    from apps.core.models import TalentMatch
    threshold = settings.AI_SCREENING_CONFIG['MID_TIER_THRESHOLD']
    live = TalentMatch.objects.filter(job=job, dismissed_at__isnull=True, added_resume__isnull=True)
    counts = live.aggregate(
        total=Count('id'),
        running=Count('id', filter=Q(status__in=[TalentMatch.PENDING, TalentMatch.PROCESSING])),
        suggested=Count('id', filter=Q(status=TalentMatch.COMPLETED, final_score__gte=threshold)),
    )
    counts['any'] = TalentMatch.objects.filter(job=job).count()
    counts['threshold'] = threshold
    return counts
