import io
from datetime import timedelta
from unittest.mock import patch

import pytest
from django import forms
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.core.form_utils import clean_applicant_name, clean_person_text, clean_phone_text
from apps.core.models import Job, Resume
from apps.core.services import ai_screener
from apps.core.services.llm_client import llm_client
from apps.core.services.schemas import ExtractionResult, LLMOutputError, parse_llm_json


GOOD_EXTRACTION = {'candidate_name': 'Nadia', 'candidate_email': '', 'candidate_phone': '', 'skills': ['Python'],
                   'work_history': [], 'education': [], 'certifications': [], 'achievements': []}


def _state(**extra):
    state = {'resume_text': 'Nadia, Python developer', 'job_description': 'Python developer',
             'resume_id': 1, 'job_type': 'software_engineering', 'error': None}
    state.update(extra)
    return state


class TestStrictLlmParsing:
    @pytest.mark.parametrize('raw', ['not json', ['a'], {}, {'skills': ['x']}])
    def test_required_keys_or_shape_missing_raise(self, raw):
        with pytest.raises(LLMOutputError):
            parse_llm_json(ExtractionResult, raw, required=ai_screener.EXTRACTION_REQUIRED_KEYS)

    def test_a_complete_answer_still_parses(self):
        parsed = parse_llm_json(ExtractionResult, GOOD_EXTRACTION, required=ai_screener.EXTRACTION_REQUIRED_KEYS)
        assert parsed.skills == ['Python']

    def test_lenient_callers_keep_the_old_defaults(self):
        assert parse_llm_json(ExtractionResult, 'garbage').skills == []

    def test_bad_extraction_is_an_error_and_is_not_cached(self):
        with patch.object(llm_client, 'invoke_json', return_value=[]), \
                patch.object(llm_client, 'discard_json') as discard:
            state = ai_screener.extract_node(_state())
        assert state['error'] and 'unreadable' in state['error']
        discard.assert_called_once()
        assert discard.call_args.kwargs == {'fast': True}

    def test_bad_matching_is_an_error(self):
        state = _state(candidate_name='Nadia', skills=['Python'], experience_years=2.0, education=[],
                       certifications=[], achievements=[])
        with patch.object(llm_client, 'invoke_json', return_value={'matched_skills': []}), \
                patch.object(llm_client, 'discard_json') as discard:
            state = ai_screener.match_node(state)
        assert 'missing' in state['error']
        discard.assert_called_once()

    def test_discard_removes_the_cached_answer(self):
        effective_sys = llm_client._json_system_prompt('sys')
        key = llm_client._get_cache_key(f'min:{effective_sys}:prompt')
        cache.set(key, {'x': 1})
        llm_client.discard_json('prompt', 'sys', fast=True)
        assert cache.get(key) is None

    @pytest.mark.django_db
    def test_a_garbled_answer_fails_the_resume_instead_of_rejecting_it(self, sample_job):
        from apps.core.services.resume_service import ResumeService
        resume = Resume.objects.create(job=sample_job, candidate_name='Nadia', raw_text='Nadia, Python developer')
        with patch.object(ResumeService, 'extract_text', return_value=resume.raw_text), \
                patch.object(ai_screener, 'detect_job_type_with_reason', return_value=('software_engineering', '')), \
                patch.object(llm_client, 'invoke_json', return_value='oops'):
            ResumeService.process_resume(resume)
        resume.refresh_from_db()
        assert resume.screening_status == 'failed'
        assert resume.recommendation == ''
        assert resume.final_score is None


class TestTextCleaning:
    @pytest.mark.parametrize('typed', ['D’Costa', 'D‘Costa', 'DʼCosta'])
    def test_phone_keyboard_apostrophes_become_plain(self, typed):
        assert clean_person_text(typed, required=True) == "D'Costa"
        assert clean_applicant_name(f'Anthony {typed}', required=True) == "Anthony D'Costa"

    def test_bangla_digits_in_phone_are_stored_as_ascii(self):
        assert clean_phone_text('০১৭১১-১২৩৪৫৬', required=True) == '01711-123456'

    def test_still_rejects_letters_in_phone(self):
        with pytest.raises(forms.ValidationError):
            clean_phone_text('call me 017', required=True)

    @pytest.mark.django_db
    def test_bangla_digit_phone_cannot_bypass_the_duplicate_check(self, client, sample_job):
        Resume.objects.create(job=sample_job, candidate_name='First', email='first@example.com',
                              phone='+8801711000000')
        pdf = io.BytesIO(b'%PDF-1.4 dup phone')
        pdf.name = 'cv.pdf'
        with patch('apps.core.tasks.screen_resume_task.delay'):
            client.post(reverse('core:careers_apply', kwargs={'slug': sample_job.slug}), {
                'candidate_name': 'Second', 'email': 'second@example.com',
                'phone': '+৮৮০১৭১১০০০০০০', 'file': pdf})
        assert Resume.objects.filter(job=sample_job).count() == 1


@pytest.mark.django_db
class TestStaleSweep:
    def _stale(self, job):
        resume = Resume.objects.create(job=job, candidate_name='Queued', screening_status='processing')
        Resume.objects.filter(pk=resume.pk).update(updated_at=timezone.now() - timedelta(hours=1))
        return resume

    @pytest.mark.parametrize('backlog, expected', [(7, 'processing'), (0, 'failed'), (None, 'failed')])
    def test_rows_waiting_behind_a_backlog_are_not_failed(self, sample_job, backlog, expected):
        resume = self._stale(sample_job)
        with patch('apps.core.services.screening_queue.screening_backlog', return_value=backlog):
            from apps.core.tasks import release_stale_screenings
            release_stale_screenings()
        resume.refresh_from_db()
        assert resume.screening_status == expected


    def test_a_long_stuck_row_is_released_even_behind_a_backlog(self, sample_job):
        resume = Resume.objects.create(job=sample_job, candidate_name='Dead worker', screening_status='processing')
        Resume.objects.filter(pk=resume.pk).update(updated_at=timezone.now() - timedelta(hours=4))
        with patch('apps.core.services.screening_queue.screening_backlog', return_value=12):
            from apps.core.tasks import release_stale_screenings
            release_stale_screenings()
        resume.refresh_from_db()
        assert resume.screening_status == 'failed'


@pytest.mark.django_db
class TestApiSourceEcho:
    def test_a_resume_read_and_written_back_unchanged_is_accepted(self, authenticated_client, sample_job):
        import json
        resume = Resume.objects.create(job=sample_job, candidate_name='Echo Back', source='careers')
        legacy = Resume.objects.create(job=sample_job, candidate_name='Legacy Row', source='')
        for row in (resume, legacy):
            body = authenticated_client.get(f'/api/resumes/{row.pk}/').json()
            payload = {k: body[k] for k in ('job', 'candidate_name', 'email', 'phone', 'source', 'source_detail')}
            response = authenticated_client.put(f'/api/resumes/{row.pk}/', json.dumps(payload),
                                                content_type='application/json')
            assert response.status_code == 200, response.content
            row.refresh_from_db()
            assert row.source == payload['source']

    def test_changing_to_an_internal_source_is_refused(self, authenticated_client, sample_job):
        import json
        resume = Resume.objects.create(job=sample_job, candidate_name='Echo Back', source='linkedin')
        response = authenticated_client.patch(f'/api/resumes/{resume.pk}/', json.dumps({'source': 'talent_pool'}),
                                              content_type='application/json')
        assert response.status_code == 400
        resume.refresh_from_db()
        assert resume.source == 'linkedin'


@pytest.mark.django_db
class TestDeletesCloseCandidateLinks:
    def _open_links(self, job):
        from apps.employee_form.models import EmployeeForm
        from apps.sei_assessment.models import AssessmentInvitation
        resume = Resume.objects.create(job=job, candidate_name='Open Links', email='o@example.com')
        form = EmployeeForm.objects.create(resume=resume, otp_verified_at=timezone.now())
        invitation = AssessmentInvitation.objects.create(resume=resume)
        return resume, form, invitation

    def _assert_closed(self, form, invitation):
        form.refresh_from_db()
        invitation.refresh_from_db()
        assert form.token_expires_at <= timezone.now() and form.otp_verified_at is None
        assert invitation.token_expires_at <= timezone.now()

    def test_job_delete_closes_links_of_candidates_without_interviews(self, authenticated_client, sample_job):
        _, form, invitation = self._open_links(sample_job)
        authenticated_client.post(reverse('core:job_delete', kwargs={'slug': sample_job.slug}))
        self._assert_closed(form, invitation)

    def test_api_job_delete_closes_links(self, authenticated_client, sample_job):
        _, form, invitation = self._open_links(sample_job)
        assert authenticated_client.delete(f'/api/jobs/{sample_job.pk}/').status_code == 204
        self._assert_closed(form, invitation)

    def test_api_resume_delete_closes_links(self, authenticated_client, sample_job):
        resume, form, invitation = self._open_links(sample_job)
        assert authenticated_client.delete(f'/api/resumes/{resume.pk}/').status_code == 204
        self._assert_closed(form, invitation)

    def test_other_jobs_are_untouched(self, authenticated_client, sample_job, user):
        other = Job.objects.create(owner=user, title='Other', status='active', description='x')
        _, form, _ = self._open_links(other)
        before = form.token_expires_at
        authenticated_client.post(reverse('core:job_delete', kwargs={'slug': sample_job.slug}))
        form.refresh_from_db()
        assert form.token_expires_at == before and form.otp_verified_at is not None
