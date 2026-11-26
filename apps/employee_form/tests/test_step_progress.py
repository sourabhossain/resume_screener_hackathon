import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.core.models import Resume
from apps.employee_form.tests.test_flow import _verified_client


@pytest.fixture
def candidate(db, sample_job):
    return Resume.objects.create(job=sample_job, candidate_name='Ayesha Rahman', email='ayesha@example.com',
                                 phone='+8801711123456', final_score=82)


def _post_section_a(client, form, name='Ayesha Rahman', mobile='+8801711123456'):
    return client.post(reverse('employee_form:step', kwargs={'token': form.token, 'step_key': 'section_a'}), {
        'candidate_full_name': name,
        'mobile_number': mobile,
        'personal_email': 'ayesha@example.com',
        'position_applied_for': form.resume.job.title,
        'nid_number': '123', 'date_of_birth': '1996-04-12',
        'present_address': 'A', 'permanent_address': 'B',
        'address_same': 'no', 'verification_consent': 'yes',
        'nid_copy': SimpleUploadedFile('n.pdf', b'%PDF-1.4 x', content_type='application/pdf'),
    })


def test_saving_an_earlier_section_keeps_later_sections_open(client, candidate):
    client, form = _verified_client(client, candidate)
    _post_section_a(client, form)
    form.refresh_from_db()
    later = form.path[3]
    form.current_step = later
    form.save(update_fields=['current_step'])

    response = _post_section_a(client, form)

    form.refresh_from_db()
    assert response.status_code == 302
    assert form.current_step == later
    step = reverse('employee_form:step', kwargs={'token': form.token, 'step_key': later})
    assert client.get(step).status_code == 200


def test_first_save_still_moves_forward(client, candidate):
    client, form = _verified_client(client, candidate)
    _post_section_a(client, form)
    form.refresh_from_db()
    assert form.current_step == form.path[1]


def test_curly_apostrophe_and_bangla_digits_are_accepted_and_normalised(client, candidate):
    client, form = _verified_client(client, candidate)
    _post_section_a(client, form, name='Anthony D’Costa', mobile='+৮৮০১৭১১১২৩৪৫৬')
    form.refresh_from_db()
    assert form.answers['candidate_full_name'] == "Anthony D'Costa"
    assert form.answers['mobile_number'] == '+8801711123456'
