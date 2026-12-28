from unittest import mock

import pytest
from django.urls import reverse

from apps.candidate_mapping.models import CandidateMapping
from apps.core.models import Resume
from apps.core.utils import revoke_candidate_links
from apps.employee_form.models import EmployeeForm
from apps.employee_form.tasks import send_employee_form_invite
from apps.hr_verification.models import HRVerification
from apps.reference_checks.models import ReferenceCheck
from apps.reference_checks.tasks import send_reference_check_request
from apps.sei_assessment.models import AssessmentInvitation
from apps.sei_assessment.tasks import send_assessment_invite


@pytest.fixture
def resume(sample_job):
    return Resume.objects.create(job=sample_job, candidate_name='Fix Case',
                                 email='fix@example.com', recruiter_status='assessment')


@pytest.mark.django_db
@pytest.mark.parametrize('model, task, sender', [
    (EmployeeForm, send_employee_form_invite, 'apps.employee_form.tasks.send_invite'),
    (AssessmentInvitation, send_assessment_invite, 'apps.sei_assessment.tasks.send_invite'),
])
def test_invited_at_is_stamped_only_after_a_successful_send(resume, model, task, sender):
    row = model.objects.create(resume=resume)
    with mock.patch(sender, side_effect=OSError('smtp down')):
        assert task(row.pk) == 'failed'
    row.refresh_from_db()
    assert row.invited_at is None and row.otp_hash and 'smtp down' in row.last_error

    with mock.patch(sender):
        assert task(row.pk) == 'sent'
    row.refresh_from_db()
    assert row.invited_at is not None and not row.last_error

    revoke_candidate_links(resume)
    row.refresh_from_db()
    assert row.invited_at is None


@pytest.mark.django_db
@pytest.mark.parametrize('status', ['rejected', 'withdrawn'])
def test_queued_form_and_referee_emails_stop_after_rejection(resume, status):
    form = EmployeeForm.objects.create(resume=resume)
    check = ReferenceCheck.objects.create(resume=resume)
    Resume.objects.filter(pk=resume.pk).update(recruiter_status=status)

    with mock.patch('apps.employee_form.tasks.send_invite') as form_send, \
            mock.patch('apps.reference_checks.tasks.send_request') as ref_send:
        assert send_employee_form_invite(form.pk) == 'closed'
        assert send_reference_check_request(check.pk) == 'closed'
    assert not form_send.called and not ref_send.called


@pytest.mark.django_db
@pytest.mark.parametrize('app, model', [
    ('hr_verification', HRVerification),
    ('candidate_mapping', CandidateMapping),
])
def test_a_save_that_raced_the_sign_off_is_refused(client, django_user_model, resume, app, model):
    django_user_model.objects.create_user(username='hr', password='hrpass123', is_staff=True)
    client.login(username='hr', password='hrpass123')
    record = model.objects.create(resume=resume)
    stale = model.objects.get(pk=record.pk)
    model.objects.filter(pk=record.pk).update(is_submitted=True)
    views = __import__(f'apps.{app}.views', fromlist=['views'])
    url = reverse(f'{app}:step', kwargs={'uuid': resume.uuid, 'step_key': views.schema.FIRST_STEP})

    with mock.patch.object(views, '_require_record', return_value=stale):
        response = client.post(url, {})

    assert response.status_code == 302 and response.url.endswith(
        reverse(f'{app}:detail', kwargs={'uuid': resume.uuid}))
    record.refresh_from_db()
    assert not record.answers and not record.completed_steps
