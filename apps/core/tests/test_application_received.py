"""A candidate who applies gets one thank-you email."""
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core import mail

from apps.core.models import Resume
from apps.core.tasks import send_application_received_email
from apps.core.tests.test_careers import _fake_pdf


def _create_resume(job, email='ali@example.com', name='Ali Hassan'):
    from apps.core.utils import compute_file_hash
    resume = Resume.objects.create(
        job=job, candidate_name=name, email=email, phone='+8801711000000',
        source='careers', source_detail='candidate_portal',
        screening_status='processing',
    )
    return resume


@pytest.mark.django_db
def test_applying_sends_one_thank_you_email(sample_job):
    resume = _create_resume(sample_job)
    send_application_received_email(resume.pk)

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ['ali@example.com'] and message.reply_to == [settings.CAREERS_REPLY_TO]
    assert message.subject == f'Thank you for applying for {sample_job.title} at RecruitAI'
    assert 'Dear Ali Hassan' in message.body and sample_job.title in message.body
    assert sample_job.title in message.alternatives[0][0]


@pytest.mark.django_db
def test_the_email_goes_once_even_if_queued_twice(sample_job):
    resume = _create_resume(sample_job)
    send_application_received_email(resume.pk)
    assert len(mail.outbox) == 1
    assert send_application_received_email(resume.pk) == 'already_sent'
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_a_broker_outage_still_takes_the_application(sample_job):
    resume = _create_resume(sample_job)
    with patch.object(send_application_received_email, 'delay', side_effect=ConnectionError('down')) as delay:
        from apps.core.utils import queue_task
        queue_task(send_application_received_email, resume.pk)
    delay.assert_called_once()
    assert Resume.objects.filter(email='ali@example.com').exists()
    assert mail.outbox == []


@pytest.mark.django_db
def test_a_rejected_application_sends_nothing(sample_job):
    resume = _create_resume(sample_job)
    send_application_received_email(resume.pk)
    assert len(mail.outbox) == 1
    mail.outbox.clear()
    send_application_received_email(resume.pk)
    assert mail.outbox == []


@pytest.mark.django_db
def test_cvs_added_by_hr_get_no_thank_you(authenticated_client, sample_job, django_capture_on_commit_callbacks):
    from django.urls import reverse
    with patch('apps.core.tasks.screen_resume_task.delay'), django_capture_on_commit_callbacks(execute=True):
        authenticated_client.post(reverse('core:resume_create', kwargs={'job_slug': sample_job.slug}),
                                  {'candidate_name': 'Added By HR', 'email': 'hr-added@example.com', 'file': _fake_pdf()})
    assert Resume.objects.filter(email='hr-added@example.com').exists()
    assert mail.outbox == []
