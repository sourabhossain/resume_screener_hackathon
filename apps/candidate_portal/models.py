import secrets
from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.db import models
from django.utils import timezone


class PortalSession(models.Model):
    OTP_DIGITS = 6
    OTP_MAX_ATTEMPTS = 5
    OTP_VALIDITY_MINUTES = 10
    SESSION_VALIDITY_HOURS = 24

    email = models.EmailField(db_index=True)
    otp_hash = models.CharField(max_length=128, blank=True)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_attempts = models.PositiveSmallIntegerField(default=0)
    otp_verified_at = models.DateTimeField(null=True, blank=True)
    session_key = models.CharField(max_length=40, unique=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['session_key'], name='portal_session_key_idx'),
        ]

    def issue_otp(self) -> str:
        otp = f"{secrets.randbelow(10 ** self.OTP_DIGITS):0{self.OTP_DIGITS}d}"
        self.otp_hash = make_password(otp)
        self.otp_expires_at = timezone.now() + timedelta(minutes=self.OTP_VALIDITY_MINUTES)
        self.otp_attempts = 0
        self.otp_verified_at = None
        return otp

    @property
    def otp_is_expired(self) -> bool:
        return bool(self.otp_expires_at and timezone.now() > self.otp_expires_at)

    @property
    def otp_is_locked(self) -> bool:
        return self.otp_attempts >= self.OTP_MAX_ATTEMPTS

    @property
    def otp_attempts_left(self) -> int:
        return max(0, self.OTP_MAX_ATTEMPTS - self.otp_attempts)

    def check_otp(self, raw: str) -> bool:
        from apps.core.utils import check_counted_otp
        return check_counted_otp(self, raw)

    @property
    def is_valid(self) -> bool:
        if not self.otp_verified_at:
            return False
        return timezone.now() < self.otp_verified_at + timedelta(hours=self.SESSION_VALIDITY_HOURS)

    def __str__(self):
        return f'PortalSession({self.email})'


class CandidateProfile(models.Model):
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'candidate_profile'

    def __str__(self):
        return self.name or self.email

    @property
    def is_complete(self) -> bool:
        return bool(self.name)
