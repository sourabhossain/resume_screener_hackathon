import uuid
from datetime import timedelta
from django.conf import settings
from django.db import models
from django.utils import timezone


class OfferTemplate(models.Model):
    name = models.CharField(max_length=200)
    body = models.TextField(
        help_text='Use {candidate_name}, {job_title}, {salary}, {start_date}, '
                  '{department}, {position}, {company_name} as placeholders.'
    )
    is_default = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', '-updated_at']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.is_default:
            OfferTemplate.objects.filter(is_default=True).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)


class OfferLetter(models.Model):
    DRAFT = 'draft'
    SENT = 'sent'
    ACCEPTED = 'accepted'
    DECLINED = 'declined'
    COUNTER = 'counter_offer'
    EXPIRED = 'expired'
    WITHDRAWN = 'withdrawn'
    STATUS_CHOICES = [
        (DRAFT, 'Draft'),
        (SENT, 'Sent'),
        (ACCEPTED, 'Accepted'),
        (DECLINED, 'Declined'),
        (COUNTER, 'Counter Offer'),
        (EXPIRED, 'Expired'),
        (WITHDRAWN, 'Withdrawn'),
    ]

    STATUS_TONES = {
        DRAFT: 'zinc',
        SENT: 'sky',
        ACCEPTED: 'emerald',
        DECLINED: 'rose',
        COUNTER: 'amber',
        EXPIRED: 'zinc',
        WITHDRAWN: 'zinc',
    }

    resume = models.ForeignKey(
        'core.Resume', on_delete=models.CASCADE, related_name='offer_letters',
    )
    template = models.ForeignKey(
        OfferTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
    )

    body_html = models.TextField()
    salary = models.CharField(max_length=200, blank=True)
    start_date = models.DateField(null=True, blank=True)
    department = models.CharField(max_length=200, blank=True)
    position = models.CharField(max_length=200, blank=True)
    additional_terms = models.TextField(blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DRAFT)
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    expires_at = models.DateTimeField(null=True, blank=True)

    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    email_error = models.CharField(max_length=500, blank=True)

    accepted_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    candidate_signature = models.TextField(blank=True)
    candidate_ip = models.GenericIPAddressField(null=True, blank=True)

    counter_offer_text = models.TextField(blank=True)
    counter_offer_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Offer for {self.resume.candidate_name} – {self.get_status_display()}"

    @property
    def tone(self):
        return self.STATUS_TONES.get(self.status, 'zinc')

    @property
    def is_expired(self):
        if self.status in (self.ACCEPTED, self.DECLINED, self.WITHDRAWN):
            return False
        return self.expires_at is not None and timezone.now() > self.expires_at

    @property
    def is_actionable(self):
        return self.status == self.SENT and not self.is_expired

    @property
    def days_until_expiry(self):
        if not self.expires_at or self.is_expired:
            return None
        delta = self.expires_at - timezone.now()
        return max(0, delta.days)

    def render_body(self):
        context = {
            'candidate_name': self.resume.candidate_name or 'Candidate',
            'job_title': self.resume.job.title,
            'salary': self.salary or '[Salary]',
            'start_date': self.start_date.strftime('%B %d, %Y') if self.start_date else '[Start Date]',
            'department': self.department or self.resume.job.department or '[Department]',
            'position': self.position or self.resume.job.title,
            'company_name': 'RecruitAI',
        }
        body = self.template.body if self.template else self.body_html
        for key, val in context.items():
            body = body.replace('{' + key + '}', str(val))
        return body

    def set_default_expiry(self):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(days=7)
