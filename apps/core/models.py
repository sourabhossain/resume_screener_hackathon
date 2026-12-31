import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone
from django.utils.text import slugify

from . import sources


class SoftDeleteManager(models.Manager):
    """Manager that filters out soft-deleted objects by default."""
    
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)
    
    def all_with_deleted(self):
        return super().get_queryset()
    
    def deleted_only(self):
        return super().get_queryset().filter(is_deleted=True)


class SoftDeleteModel(models.Model):
    """Abstract base model with soft delete functionality."""
    
    is_deleted = models.BooleanField(default=False, db_default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    
    objects = SoftDeleteManager()
    all_objects = models.Manager()
    
    class Meta:
        abstract = True
    
    def soft_delete(self):
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=['is_deleted', 'deleted_at'])
    
    def restore(self):
        self.is_deleted = False
        self.deleted_at = None
        self.save(update_fields=['is_deleted', 'deleted_at'])


class LiveResumeManager(SoftDeleteManager):
    """Résumés that are not deleted and whose job is not deleted either.

    Deleting a job hides its candidates everywhere at once: no detail page, no
    talent pool, no status change that would email a form for a job that no
    longer exists. Restoring the job brings them back.
    """

    def get_queryset(self):
        return super().get_queryset().filter(job__is_deleted=False)


class Job(SoftDeleteModel):
    """Job Description model - stores job postings for resume screening."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('closed', 'Closed'),
    ]

    EMPLOYMENT_TYPE_CHOICES = [
        ('full_time', 'Full-time'),
        ('part_time', 'Part-time'),
        ('contract', 'Contract'),
        ('freelance', 'Freelance'),
        ('internship', 'Internship'),
    ]

    LOCATION_TYPE_CHOICES = [
        ('on_site', 'On-site'),
        ('remote', 'Remote'),
        ('hybrid', 'Hybrid'),
    ]

    # The recruiter who created this job, recorded for attribution. Not an
    # access boundary: everyone in the company shares one pipeline, so any
    # signed-in recruiter can open and edit any job and candidate. The API's
    # job `restore` action is the one place that checks it.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Deleting a staff account must never take the jobs and every
        # candidate, form and upload under them with it.
        on_delete=models.SET_NULL,
        related_name='jobs',
        null=True,
        blank=True,
        db_index=True,
    )
    title = models.CharField(max_length=255)
    # Public, URL-safe identifier for the careers pages (avoids exposing the numeric id).
    slug = models.SlugField(max_length=255, unique=True, blank=True, null=True)
    description = models.TextField(blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    file = models.FileField(upload_to='jobs/', blank=True, null=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='draft')
    employment_type = models.CharField(max_length=20, choices=EMPLOYMENT_TYPE_CHOICES, blank=True)
    location_type = models.CharField(max_length=10, choices=LOCATION_TYPE_CHOICES, blank=True)
    location = models.CharField(max_length=255, blank=True)
    posted_date = models.DateField(null=True, blank=True)
    closing_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    file_type = models.CharField(max_length=50, blank=True)
    

    required_skills = models.JSONField(default=list, blank=True, help_text="Required skills for matching")
    required_experience = models.FloatField(null=True, blank=True, help_text="Required years of experience")
    required_education = models.JSONField(default=list, blank=True, help_text="Required education levels")

    # Instrument keys from apps.sei_assessment.instruments. Empty means this
    # job sends no assessment at all, which is the default: a job has to ask
    # for a questionnaire before a candidate in Assessment / Test is sent one.
    assessments = models.JSONField(
        default=list, blank=True,
        help_text="Assessments emailed to a candidate when they are shortlisted")

    # How long the candidate has, from the moment the link is sent, to finish
    # every part. A part already running when it closes keeps its own timer.
    ASSESSMENT_WINDOW_CHOICES = [
        (24, '24 hours'),
        (48, '2 days'),
        (72, '3 days'),
        (168, '7 days'),
    ]
    assessment_window_hours = models.PositiveSmallIntegerField(
        choices=ASSESSMENT_WINDOW_CHOICES, default=168,
        help_text="Hours a candidate has to finish the assessments once the link is sent")
    
    class Meta:
        db_table = 'job_description'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'is_deleted'], name='job_status_deleted_idx'),
            models.Index(fields=['-created_at'], name='job_created_idx'),
            models.Index(fields=['title'], name='job_title_idx'),
        ]
    
    def __str__(self):
        return self.title

    def _generate_unique_slug(self):
        base = slugify(self.title) or 'job'
        slug = base
        n = 2
        # all_objects so a soft-deleted job's slug isn't silently reused
        while Job.all_objects.filter(slug=slug).exclude(pk=self.pk).exists():
            slug = f"{base}-{n}"
            n += 1
        return slug

    def save(self, *args, **kwargs):
        # Generate the slug once at creation and keep it stable so public URLs don't break.
        if not self.slug:
            self.slug = self._generate_unique_slug()
        super().save(*args, **kwargs)

    @property
    def active_resumes(self):
        return self.resumes.filter(is_deleted=False)


class Resume(SoftDeleteModel):
    """Resume model - stores candidate resumes and their screening results."""

    objects = LiveResumeManager()
    all_objects = models.Manager()
    
    TIER_CHOICES = [
        ('low', 'Low'),
        ('mid', 'Mid'),
        ('top', 'Top'),
    ]
    
    RECOMMENDATION_CHOICES = [
        ('interview', 'Interview'),
        ('talent_pool', 'Talent Pool'),
        ('reject', 'Reject'),
    ]
    
    # Opaque public identifier used in recruiter URLs instead of the numeric pk.
    uuid = models.UUIDField(default=uuid.uuid4, editable=False, unique=True, null=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    job = models.ForeignKey(
        Job,
        on_delete=models.CASCADE,
        related_name='resumes',
        db_column='job_id'
    )
    file_name = models.CharField(max_length=255, blank=True)
    file = models.FileField(upload_to='resumes/', blank=True, null=True)
    candidate_name = models.CharField(max_length=255)
    raw_text = models.TextField(blank=True)
    tier = models.CharField(max_length=10, choices=TIER_CHOICES, blank=True)
    recommendation = models.CharField(max_length=20, choices=RECOMMENDATION_CHOICES, blank=True)
    matched_skills = models.JSONField(default=list, blank=True)
    missing_skills = models.JSONField(default=list, blank=True)
    _score_validators = [MinValueValidator(0), MaxValueValidator(100)]
    experience_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    education_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    skills_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    final_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    file_type = models.CharField(max_length=50, blank=True)
    

    skills = models.JSONField(default=list, blank=True, help_text="Extracted skills from resume")
    education = models.JSONField(default=list, blank=True, help_text="Extracted education")
    certifications = models.JSONField(default=list, blank=True, help_text="Extracted certifications")
    achievements = models.JSONField(default=list, blank=True, help_text="Extracted quantifiable achievements")
    experience_years = models.FloatField(null=True, blank=True, help_text="Total years of experience")
    certification_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    achievement_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    reasoning = models.TextField(blank=True, help_text="AI reasoning for recommendation")
    # The ranking sheet's own wording, kept apart for the Excel download:
    # verdict, experience ("20+ yrs"), position, education, certifications,
    # strengths and gaps.
    screening_summary = models.JSONField(default=dict, blank=True)

    # Whether HR has reviewed this CV. Set by hand, exactly like recruiter
    # status: opening the page is not the same as having read it, and a queue
    # that marked itself would be worthless the first time somebody clicked
    # through a list.
    SEEN_STATUS_CHOICES = [
        ('unseen', 'Not Seen'),
        ('seen', 'Seen'),
    ]
    SEEN_STATUS_TONES = {
        'unseen': 'amber',
        'seen': 'emerald',
    }
    seen_status = models.CharField(
        max_length=10,
        choices=SEEN_STATUS_CHOICES,
        default='unseen',
        blank=True,
        db_index=True,
    )
    
    SCREENING_STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('needs_review', 'Needs Review'),
        ('failed', 'Failed'),
    ]
    screening_status = models.CharField(
        max_length=20,
        choices=SCREENING_STATUS_CHOICES,
        default='pending'
    )

    # SHA-256 of the uploaded file — used to detect duplicate submissions for the same job.
    file_hash = models.CharField(max_length=64, blank=True, db_index=True)

    source = models.CharField(max_length=20, choices=sources.CHOICES, blank=True, db_index=True)
    source_detail = models.CharField(max_length=100, blank=True)

    # Link Verification
    extracted_links = models.JSONField(default=list, blank=True)
    verification_results = models.JSONField(default=dict, blank=True)
    verification_status = models.CharField(
        max_length=20,
        choices=[
            ('pending', 'Pending'),
            ('processing', 'Processing'),
            ('completed', 'Completed'),
            ('failed', 'Failed'),
            ('skipped', 'Skipped'),
        ],
        default='pending'
    )
    verification_score = models.FloatField(null=True, blank=True, validators=_score_validators)
    verified_at = models.DateTimeField(null=True, blank=True)

    # In pipeline order. Keys already stored in the database keep their value
    # (new, phone_screen, offer_extended, hired) under the client's labels, so
    # no stored row changes meaning.
    RECRUITER_STATUS_CHOICES = [
        ('new', 'New CV'),
        ('shortlisted', 'Shortlisted'),
        ('phone_screen', 'Phone Screening'),
        ('assessment', 'Assessment / Test'),
        ('interviewing', 'Interviewing'),
        ('selected', 'Selected'),
        ('info_received', 'Candidate Information Received'),
        ('bgv_completed', 'Background Verification Completed'),
        ('offer_extended', 'Offer Letter Sent'),
        ('pre_onboarding', 'Pre-Onboarding'),
        ('hired', 'Onboarded'),
        ('rejected', 'Rejected'),
        ('withdrawn', 'Withdrawn'),
    ]
    recruiter_status = models.CharField(
        max_length=20,
        choices=RECRUITER_STATUS_CHOICES,
        default='new',
        blank=True,
    )
    # Pre-Onboarding checklist: item key -> {'at': ISO time, 'by': user id, 'by_name': name}.
    onboarding_checklist = models.JSONField(default=dict, blank=True)
    # The rejection email, sent from the candidate page once status is Rejected.
    rejection_email_sent_at = models.DateTimeField(null=True, blank=True)
    rejection_email_sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='rejection_emails_sent')
    rejection_email_error = models.CharField(max_length=500, blank=True)

    # Tracks whether a recruiter manually changed AI-generated scores.
    score_manually_edited = models.BooleanField(default=False)
    score_edited_at = models.DateTimeField(null=True, blank=True)
    score_edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='edited_resumes',
    )

    class Meta:
        db_table = 'resumes'
        ordering = [F('final_score').desc(nulls_last=True), '-created_at']
        indexes = [
            models.Index(fields=['job', 'is_deleted'], name='resume_job_deleted_idx'),
            models.Index(fields=['tier'], name='resume_tier_idx'),
            models.Index(fields=['-final_score'], name='resume_score_idx'),
            models.Index(fields=['screening_status'], name='resume_status_idx'),
            models.Index(fields=['job', 'seen_status'],
                         name='resume_job_seen_idx'),
            # The pipeline's status tabs and its newest/oldest/name sorts, so a
            # page of a 10,000-CV job is read from the index, not file-sorted.
            models.Index(fields=['job', 'is_deleted', 'recruiter_status'], name='resume_job_rstatus_idx'),
            models.Index(fields=['job', 'is_deleted', 'created_at'], name='resume_job_created_idx'),
            models.Index(fields=['job', 'is_deleted', 'candidate_name'], name='resume_job_name_idx'),
            # The dashboard's date ranges and the stale link-check sweep.
            models.Index(fields=['created_at'], name='resume_created_idx'),
            models.Index(fields=['verification_status', 'updated_at'], name='resume_verif_updated_idx'),
        ]
        constraints = [
            # The same file cannot be submitted twice for one job. MySQL does not
            # support conditional unique constraints, so `migrate` skips this one
            # (models.W036) and duplicates there are stopped only by the
            # .exists() checks before each save, which two concurrent identical
            # submissions can both pass.
            models.UniqueConstraint(
                fields=['job', 'file_hash'],
                condition=Q(is_deleted=False) & ~Q(file_hash=''),
                name='uniq_active_resume_file_per_job',
            ),
        ]
    
    def __str__(self):
        return f"{self.candidate_name} - {self.job.title}"

    # Colour tone for the recruiter-status badge, grouped by phase: screening,
    # interview, after selection, onboarding. The picker reads these from the
    # options it is given (see recruiter_status_options).
    RECRUITER_STATUS_TONES = {
        'new': 'zinc',
        'shortlisted': 'sky',
        'phone_screen': 'cyan',
        'assessment': 'cyan',
        'interviewing': 'indigo',
        'selected': 'indigo',
        'info_received': 'violet',
        'bgv_completed': 'violet',
        'offer_extended': 'violet',
        'pre_onboarding': 'emerald',
        'hired': 'emerald',
        'rejected': 'rose',
        'withdrawn': 'amber',
    }
    RECRUITER_STATUS_HINTS = {
        'new': 'Recently added to pipeline',
        'shortlisted': 'Passed initial screening',
        'phone_screen': 'Phone screening call',
        'assessment': 'Sends the assessment link',
        'interviewing': 'Interview process under way',
        'selected': 'Sends the information form',
        'info_received': 'Information form submitted',
        'bgv_completed': 'HR verification signed off',
        'offer_extended': 'Offer letter issued',
        'pre_onboarding': 'Joining checklist in progress',
        'hired': 'Joined the company',
        'rejected': 'Not proceeding',
        'withdrawn': 'Candidate withdrew',
    }
    RECRUITER_STATUS_OUTCOMES = {'hired', 'rejected', 'withdrawn'}
    # Forward order for automatic updates; outcomes are never moved by the system.
    PIPELINE_ORDER = [key for key, _ in RECRUITER_STATUS_CHOICES
                      if key not in ('rejected', 'withdrawn')]

    ONBOARDING_CHECKLIST = [
        ('id_card', 'ID Card Requisition'),
        ('visiting_card', 'Visiting Card Requisition'),
        ('laptop', 'Laptop Requisition'),
        ('documents_printed', 'Required Documents Printed'),
        ('nda_appointment', 'NDA / Appointment Documents Prepared'),
        ('joining_documents', 'Joining Documents Completed'),
    ]

    @property
    def is_seen(self) -> bool:
        return self.seen_status == 'seen'

    @property
    def score_standing(self):
        """Percentile among everyone scored for the same job (see apps.core.standing)."""
        from apps.core.standing import score_standing
        return score_standing(self)

    @property
    def seen_status_tone(self) -> str:
        return self.SEEN_STATUS_TONES.get(self.seen_status or 'unseen', 'amber')

    def seen_status_options(self):
        """Choices annotated with tone + current flag, for the picker."""
        current = self.seen_status or 'unseen'
        return [
            {'value': value, 'label': label,
             'tone': self.SEEN_STATUS_TONES.get(value, 'zinc'),
             'current': value == current}
            for value, label in self.SEEN_STATUS_CHOICES
        ]

    @property
    def pipeline_stages(self):
        labels = dict(self.RECRUITER_STATUS_CHOICES)
        current = self.recruiter_status or 'new'
        try:
            current_idx = self.PIPELINE_ORDER.index(current)
        except ValueError:
            current_idx = -1
        return [
            {'key': k, 'label': labels[k], 'current': k == current,
             'done': self.PIPELINE_ORDER.index(k) < current_idx if current_idx >= 0 else False}
            for k in self.PIPELINE_ORDER
        ]

    @property
    def recruiter_status_tone(self) -> str:
        return self.RECRUITER_STATUS_TONES.get(self.recruiter_status or 'new', 'zinc')

    @property
    def onboarding_items(self):
        """The checklist with each item's done state, for the candidate page."""
        from django.utils.dateparse import parse_datetime
        done = self.onboarding_checklist or {}
        items = []
        for key, label in self.ONBOARDING_CHECKLIST:
            entry = dict(done.get(key) or {})
            # Stored as a UTC ISO string; shown as a date and time in Dhaka.
            entry['at'] = parse_datetime(entry['at']) if entry.get('at') else None
            items.append({'key': key, 'label': label, 'done': key in done, **entry})
        return items

    @property
    def onboarding_done_count(self) -> int:
        done = self.onboarding_checklist or {}
        return sum(1 for key, _ in self.ONBOARDING_CHECKLIST if key in done)

    @property
    def onboarding_complete(self) -> bool:
        return self.onboarding_done_count == len(self.ONBOARDING_CHECKLIST)

    @property
    def rejection_email_status(self) -> str:
        """'sent', 'pending' (rejected, not yet sent) or '' when not rejected."""
        if self.rejection_email_sent_at:
            return 'sent'
        return 'pending' if self.recruiter_status == 'rejected' else ''

    @classmethod
    def status_option_catalog(cls):
        """Every status with its tone, hint and group. The pipeline table keeps
        one copy of these per page and each row's picker copies it on opening
        (static/js/cv-viewer.js), instead of every row carrying all of them."""
        return [
            {
                'value': value,
                'label': label,
                'tone': cls.RECRUITER_STATUS_TONES.get(value, 'zinc'),
                'hint': cls.RECRUITER_STATUS_HINTS.get(value, ''),
                'outcome': value in cls.RECRUITER_STATUS_OUTCOMES,
            }
            for value, label in cls.RECRUITER_STATUS_CHOICES
        ]

    def recruiter_status_options(self):
        """The catalog with this candidate's current status marked. Django
        templates can't index a dict by a loop variable, so it is resolved here."""
        current = self.recruiter_status or 'new'
        return [
            {
                **opt,
                'current': opt['value'] == current,
                # Onboarded waits for the whole Pre-Onboarding checklist.
                'blocked': opt['value'] == 'hired' and opt['value'] != current and not self.onboarding_complete,
            }
            for opt in self.status_option_catalog()
        ]

    def assign_tier_and_recommendation_from_final_score(self) -> None:
        """Align tier and decision with final_score using AI_SCREENING_CONFIG thresholds."""
        if self.final_score is None:
            return
        cfg = settings.AI_SCREENING_CONFIG
        score = self.final_score
        if score >= cfg['TOP_TIER_THRESHOLD']:
            self.tier = 'top'
            self.recommendation = 'interview'
        elif score >= cfg['MID_TIER_THRESHOLD']:
            self.tier = 'mid'
            self.recommendation = 'talent_pool'
        else:
            self.tier = 'low'
            self.recommendation = 'reject'

    @property
    def source_label(self) -> str:
        return sources.label(self.source, self.source_detail)

    def save(self, *args, **kwargs):
        self.assign_tier_and_recommendation_from_final_score()
        super().save(*args, **kwargs)


class StatusChange(models.Model):
    """One change of a candidate's recruiter status: who, when, from what, to what."""

    MANUAL, AUTO = 'manual', 'auto'
    SOURCE_CHOICES = [(MANUAL, 'Changed by a recruiter'), (AUTO, 'Updated automatically')]

    resume = models.ForeignKey(Resume, on_delete=models.CASCADE, related_name='status_changes')
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=MANUAL)
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.resume_id}: {self.from_status or "-"} -> {self.to_status}'

    @property
    def from_label(self) -> str:
        return dict(Resume.RECRUITER_STATUS_CHOICES).get(self.from_status, self.from_status)

    @property
    def to_label(self) -> str:
        return dict(Resume.RECRUITER_STATUS_CHOICES).get(self.to_status, self.to_status)


class ResumeNote(models.Model):
    """Internal recruiter notes attached to a resume."""
    resume = models.ForeignKey(Resume, on_delete=models.CASCADE, related_name='notes')
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='resume_notes',
    )
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Note on {self.resume.candidate_name} by {self.author}"


class TalentMatch(models.Model):
    PENDING, PROCESSING, COMPLETED, FAILED = 'pending', 'processing', 'completed', 'failed'
    STATUS_CHOICES = [
        (PENDING, 'Queued'),
        (PROCESSING, 'Matching'),
        (COMPLETED, 'Matched'),
        (FAILED, 'Failed'),
    ]

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='talent_matches')
    resume = models.ForeignKey(Resume, on_delete=models.CASCADE, related_name='talent_matches')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    overlap = models.FloatField(default=0)
    final_score = models.FloatField(null=True, blank=True)
    matched_skills = models.JSONField(default=list, blank=True)
    missing_skills = models.JSONField(default=list, blank=True)
    reasoning = models.TextField(blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=300, blank=True)
    added_resume = models.ForeignKey(
        Resume, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    dismissed_at = models.DateTimeField(null=True, blank=True)
    dismissed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = [F('final_score').desc(nulls_last=True), '-overlap', 'id']
        constraints = [
            models.UniqueConstraint(fields=['job', 'resume'], name='uniq_talent_match_per_job'),
        ]

    def __str__(self):
        return f'{self.resume_id} -> {self.job_id} ({self.status})'

    @property
    def is_open(self) -> bool:
        return self.status in (self.PENDING, self.PROCESSING)

    @property
    def tier(self) -> str:
        if self.final_score is None:
            return ''
        cfg = settings.AI_SCREENING_CONFIG
        if self.final_score >= cfg['TOP_TIER_THRESHOLD']:
            return 'top'
        return 'mid' if self.final_score >= cfg['MID_TIER_THRESHOLD'] else 'low'


class AuditLog(models.Model):
    ACTION_CHOICES = [
        ('view', 'Viewed'),
        ('edit', 'Edited'),
        ('download', 'Downloaded'),
        ('export', 'Exported'),
        ('email', 'Email sent'),
        ('note', 'Note added'),
        ('status', 'Status changed'),
        ('login', 'Logged in'),
    ]
    resume = models.ForeignKey('Resume', on_delete=models.CASCADE, related_name='audit_logs',
                               null=True, blank=True)
    job = models.ForeignKey('Job', on_delete=models.CASCADE, related_name='audit_logs',
                            null=True, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                             null=True, blank=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    detail = models.CharField(max_length=500, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'audit_log'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at'], name='audit_created_idx'),
            models.Index(fields=['resume', '-created_at'], name='audit_resume_idx'),
        ]

    def __str__(self):
        return f'{self.action} {self.resume_id or self.job_id} by {self.user_id}'


def log_audit(*, resume=None, job=None, user=None, action, detail='', request=None):
    ip = None
    if request:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        ip = xff.split(',')[0].strip() or request.META.get('REMOTE_ADDR')
    AuditLog.objects.create(
        resume=resume, job=job, user=user, action=action,
        detail=detail[:500], ip_address=ip,
    )


class EmailTemplate(models.Model):
    CATEGORY_CHOICES = [
        ('status', 'Status Update'),
        ('rejection', 'Rejection'),
        ('offer', 'Offer'),
        ('general', 'General'),
    ]

    name = models.CharField(max_length=100, unique=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='general')
    subject = models.CharField(max_length=255)
    body_html = models.TextField()
    body_text = models.TextField(blank=True)
    is_default = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', 'name']

    def __str__(self):
        return f'{self.name} ({self.get_category_display()})'


class Webhook(models.Model):
    EVENT_CHOICES = [
        ('status_change', 'Candidate status changed'),
        ('application_new', 'New application received'),
        ('screening_done', 'Screening completed'),
    ]

    name = models.CharField(max_length=100)
    url = models.URLField()
    secret = models.CharField(max_length=64, blank=True)
    events = models.JSONField(default=list)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class Activity(models.Model):
    ACTION_TYPES = [
        ('status_change', 'Status Change'),
        ('note_added', 'Note Added'),
        ('interview_scheduled', 'Interview Scheduled'),
        ('interview_completed', 'Interview Completed'),
        ('form_sent', 'Form Sent'),
        ('assessment_sent', 'Assessment Sent'),
        ('candidate_applied', 'Candidate Applied'),
        ('offer_extended', 'Offer Extended'),
        ('rejection_sent', 'Rejection Sent'),
        ('verification_completed', 'Verification Completed'),
    ]

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='activities')
    resume = models.ForeignKey(
        'Resume', on_delete=models.CASCADE,
        null=True, blank=True, related_name='activities')
    job = models.ForeignKey(
        'Job', on_delete=models.CASCADE,
        null=True, blank=True, related_name='activities')
    action_type = models.CharField(max_length=30, choices=ACTION_TYPES)
    description = models.CharField(max_length=500)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['action_type', '-created_at']),
            models.Index(fields=['job', '-created_at']),
        ]

    def __str__(self):
        return f'{self.get_action_type_display()}: {self.description[:60]}'


class WorkflowRule(models.Model):
    TRIGGER_CHOICES = [
        ('status_enter', 'Candidate enters status'),
        ('score_above', 'Score is above threshold'),
        ('score_below', 'Score is below threshold'),
        ('days_in_status', 'Days in current status exceeds'),
    ]

    ACTION_CHOICES = [
        ('advance_status', 'Move to next status'),
        ('set_status', 'Set specific status'),
        ('send_email', 'Send email notification'),
        ('add_note', 'Add automatic note'),
    ]

    name = models.CharField(max_length=100)
    job = models.ForeignKey('Job', on_delete=models.CASCADE, related_name='workflow_rules',
                            null=True, blank=True)
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES)
    trigger_value = models.CharField(max_length=100)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    action_value = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name
