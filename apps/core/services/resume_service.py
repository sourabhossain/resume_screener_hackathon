import os
import logging

from celery.exceptions import SoftTimeLimitExceeded
import re
from typing import Dict, Any

from django.db import transaction

from apps.core.exceptions import (
    DocumentExtractionError,
    AIScreeningError,
    MissingJobDescriptionError
)
from apps.core.types import ScreeningResult

logger = logging.getLogger(__name__)


def _name_from_filename(file_name: str) -> str:
    """The placeholder bulk upload derives from a file name (see resume_bulk_create)."""
    base = os.path.splitext(os.path.basename(file_name or ''))[0]
    return base.replace('_', ' ').replace('-', ' ').strip()[:255]


def _name_is_placeholder(resume) -> bool:
    """Whether the stored name was guessed rather than typed by a person."""
    current = (resume.candidate_name or '').strip()
    return (not current or current.lower() == 'unknown'
            or current == _name_from_filename(resume.file_name))


def _usable_ai_name(raw) -> str:
    """The model's name for the candidate, cleaned, or '' if it has none."""
    from apps.core.form_utils import clean_person_text
    from django import forms as dj_forms
    name = ' '.join(str(raw or '').split())[:255]
    if not name or name.lower() in ('unknown', 'n/a', 'none', 'null'):
        return ''
    try:
        return clean_person_text(name) or ''
    except dj_forms.ValidationError:
        return ''


class ResumeService:

    @staticmethod
    def extract_text(resume) -> str:
        from apps.core.services.document_extractor import DocumentExtractor

        if resume.raw_text:
            return resume.raw_text

        if not resume.file:
            raise DocumentExtractionError("No file attached to resume")

        try:
            text = DocumentExtractor.extract(resume.file.path)
            if not text or not text.strip():
                raise DocumentExtractionError(
                    "No text could be read from the file, even with OCR. "
                    "It may be a blank page, a very low-quality scan, or a picture "
                    "without readable writing. Please upload a text-based PDF or DOCX.",
                    file_path=resume.file.path
                )
            resume.raw_text = text
            resume.save(update_fields=['raw_text'])
            return text
        except DocumentExtractionError:
            raise
        except Exception as e:
            if isinstance(e, SoftTimeLimitExceeded):
                raise
            raise DocumentExtractionError(str(e), file_path=resume.file.path)

    # Matches BD numbers (+8801x / 01x) and generic international numbers
    _PHONE_RE = re.compile(
        r'(?:\+?880[\s \-]?|0)1[3-9][\d]{8}'      # BD: +880-1XXXXXXXXX or 01XXXXXXXXX
        r'|\+\d[\d\s\(\)\-]{9,16}\d'                     # International: +X...
    )
    _EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')

    @classmethod
    def _extract_email(cls, text: str):
        """Return (email_str, position) or ('', -1). Handles PDF spacing artifacts."""
        m = cls._EMAIL_RE.search(text)
        if m:
            return m.group(0), m.start()
        # PDF artifact: letters with spurious spaces — clean window around each @
        for at_m in re.finditer(r'@', text):
            pos = at_m.start()
            window = text[max(0, pos - 60): pos + 60]
            cleaned = re.sub(r'(?<=[A-Za-z0-9._%+\-@]) (?=[A-Za-z0-9._%+\-@])', '', window)
            m2 = cls._EMAIL_RE.search(cleaned)
            if m2:
                return m2.group(0), pos
        return '', -1

    @classmethod
    def _extract_phone(cls, text: str, email_pos: int = -1) -> str:
        """Return the candidate's own phone.
        When multiple phones exist (e.g. a reference contact), prefers the phone
        nearest to the candidate's email address in the extracted text.
        """
        matches = [(m.start(), re.sub(r'[\s ]', '', m.group(0))) for m in cls._PHONE_RE.finditer(text)]
        if not matches:
            return ''
        if len(matches) == 1:
            return matches[0][1]
        # Prefer the phone nearest to the email (same contact block)
        if email_pos >= 0:
            return min(matches, key=lambda x: abs(x[0] - email_pos))[1]
        # No email: take the last match (candidate's info often comes last in
        # multi-column PDFs where the extractor reads columns sequentially)
        return matches[-1][1]

    @classmethod
    def _fill_contact_info(cls, resume, text: str) -> None:
        """Fill email/phone from CV text only if the recruiter left them blank."""
        update_fields = []
        email_pos = -1

        if not resume.email:
            email, email_pos = cls._extract_email(text)
            if email:
                resume.email = email
                update_fields.append('email')
        else:
            # Find position of existing email so phone search is anchor-correct
            m = re.search(re.escape(resume.email), text)
            email_pos = m.start() if m else -1

        if not resume.phone:
            phone = cls._extract_phone(text, email_pos)
            if phone:
                resume.phone = phone
                update_fields.append('phone')

        if update_fields:
            resume.save(update_fields=update_fields)

    @staticmethod
    def run_screening(resume) -> ScreeningResult:
        from apps.core.services.ai_screener import screen_resume

        if not resume.job.description:
            raise MissingJobDescriptionError(resume.job.id)

        if not resume.raw_text:
            raise AIScreeningError("No resume text available", stage="extraction")

        result = screen_resume(resume.raw_text, resume.job.description, resume_id=resume.id, job_type="")

        if result.get('error'):
            raise AIScreeningError(result['error'], stage="screening",
                                   transient=result.get('error_type') == 'transient')

        return result

    @staticmethod
    def apply_screening_result(resume, result: ScreeningResult) -> None:
        # The detector could not confidently assign a job family. Park the
        # resume for a human to pick the family and re-screen, rather than
        # scoring it against a guessed role.
        if result.get('needs_review'):
            from apps.core.models import Resume as ResumeModel
            # Persist WHY it was flagged (from the detector) so the recruiter can
            # see the specific reason in the UI, not just a generic message.
            # The old score and decision go too: a résumé waiting for review
            # must not keep counting in the talent pool or interview numbers.
            ResumeModel.objects.filter(pk=resume.pk).update(
                screening_status='needs_review',
                reasoning=result.get('reasoning', '') or '',
                final_score=None, tier='', recommendation='',
            )
            return

        with transaction.atomic():
            from apps.core.models import Resume as ResumeModel
            resume = ResumeModel.objects.select_for_update().get(pk=resume.pk)

            name = _usable_ai_name(result.get('candidate_name'))
            if name and _name_is_placeholder(resume):
                resume.candidate_name = name
            # Only fill contact details from the AI result when they are still
            # blank — i.e. neither typed by the user in the form nor recovered by
            # the earlier regex extraction (_fill_contact_info). This prevents AI
            # output from overwriting recruiter- or candidate-provided values.
            # The model's output is checked like typed input: a malformed email
            # would receive the invitations, and two numbers in one string
            # overflow the column and fail the whole screening.
            if not resume.email and result.get('candidate_email'):
                from django.core.exceptions import ValidationError
                from django.core.validators import validate_email
                candidate_email = str(result['candidate_email']).strip()[:254]
                try:
                    validate_email(candidate_email)
                    resume.email = candidate_email
                except ValidationError:
                    pass
            if not resume.phone and result.get('candidate_phone'):
                resume.phone = str(result['candidate_phone']).strip()[:20]
            resume.skills = result.get('skills', [])
            resume.education = result.get('education', [])
            resume.certifications = result.get('certifications', [])
            resume.achievements = result.get('achievements', [])
            resume.experience_years = round(result.get('experience_years', 0), 1)
            resume.matched_skills = result.get('matched_skills', [])
            resume.missing_skills = result.get('missing_skills', [])
            resume.skills_score = round(result.get('skill_score', 0))
            resume.experience_score = round(result.get('experience_score', 0))
            resume.education_score = round(result.get('education_score', 0))
            resume.certification_score = round(result.get('certification_score', 0))
            resume.achievement_score = round(float(result.get('achievement_score') or 0))
            resume.final_score = round(result.get('final_score', 0))
            resume.reasoning = result.get('reasoning', '')
            resume.screening_status = 'completed'
            # These scores are the model's, not a person's: a fresh screening
            # replaces any manual edit, so the "manually edited" mark goes too.
            resume.score_manually_edited = False
            resume.save()

        # Links are checked now only for a shortlisted candidate; the rest
        # wait for shortlisting (services/verification_gate.py).
        from apps.core.services.verification_gate import after_screening
        after_screening(resume)

    @classmethod
    def process_resume(cls, resume) -> Dict[str, Any]:
        try:
            # updated_at is the stale-screening sweep's clock: it must count
            # from now, when the work starts, not from when the CV was queued.
            resume.screening_status = 'processing'
            resume.save(update_fields=['screening_status', 'updated_at'])
            original_hash = resume.file_hash

            raw_text = cls.extract_text(resume)
            cls._fill_contact_info(resume, raw_text)
            result = cls.run_screening(resume)

            resume.refresh_from_db(fields=['file_hash'])
            if original_hash and resume.file_hash != original_hash:
                logger.warning('screening.stale resume=%s (file changed mid-run)', resume.id)
                return {'success': False, 'error': 'CV changed during screening', 'error_type': 'stale'}

            cls.apply_screening_result(resume, result)

            # apply_screening_result saves a separately-fetched instance, so this
            # caller's `resume` is stale; refresh before logging/returning its fields.
            resume.refresh_from_db()

            if resume.screening_status == 'needs_review':
                logger.info(f"Resume {resume.id} flagged for manual review (job family uncertain)")
                return {
                    'success': True,
                    'resume_id': resume.id,
                    'needs_review': True,
                    'screening_status': 'needs_review',
                }

            logger.info(f"Completed processing resume {resume.id}: Score={resume.final_score}")

            return {
                'success': True,
                'resume_id': resume.id,
                'candidate_name': resume.candidate_name,
                'final_score': resume.final_score,
                'tier': resume.tier,
                'recommendation': resume.recommendation
            }

        except SoftTimeLimitExceeded:
            # The task's own handler marks the row failed with a timeout reason.
            raise

        except DocumentExtractionError as e:
            logger.error(f"Document extraction failed for resume {resume.id}: {e}")
            cls._mark_failed(resume, f"Couldn't read the résumé file — {e}")
            return {'success': False, 'error': str(e), 'error_type': 'extraction'}

        except AIScreeningError as e:
            if getattr(e, 'transient', False):
                raise
            logger.error(f"AI screening failed for resume {resume.id}: {e}")
            cls._mark_failed(resume, f"AI screening error — {e}")
            return {'success': False, 'error': str(e), 'error_type': 'screening'}

        except MissingJobDescriptionError as e:
            logger.error(f"Missing job description for resume {resume.id}: {e}")
            cls._mark_failed(
                resume,
                "This job has no description, so the résumé couldn't be screened. "
                "Add a job description, then re-run screening.",
            )
            return {'success': False, 'error': str(e), 'error_type': 'job_description'}

        except Exception as e:
            from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError
            if isinstance(e, (APIConnectionError, APITimeoutError, InternalServerError, RateLimitError)):
                raise
            logger.exception(f"Unexpected error processing resume {resume.id}: {e}")
            cls._mark_failed(resume, f"Unexpected error during screening — {e}")
            return {'success': False, 'error': str(e), 'error_type': 'unknown'}

    @staticmethod
    def _mark_failed(resume, reason: str) -> None:
        """Mark a résumé failed AND persist WHY (shown on the Screening Failed page)."""
        resume.screening_status = 'failed'
        resume.reasoning = reason
        resume.final_score = None
        resume.tier = ''
        resume.recommendation = ''
        resume.save(update_fields=[
            'screening_status', 'reasoning', 'final_score', 'tier', 'recommendation',
        ])
