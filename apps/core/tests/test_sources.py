import io
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.core import sources
from apps.core.dashboard import source_table
from apps.core.models import Resume


def _pdf(name='resume.pdf', body=b'%PDF-1.4 source test'):
    buf = io.BytesIO(body)
    buf.name = name
    return buf


def _apply(client, job, query='', extra=None, email='ali@example.com'):
    data = {'candidate_name': 'Ali Hassan', 'email': email, 'phone': '+8801711000000', 'file': _pdf()}
    data.update(extra or {})
    url = reverse('core:careers_apply', kwargs={'slug': job.slug}) + query
    with patch('apps.core.tasks.screen_resume_task.delay'):
        return client.post(url, data)


@pytest.mark.parametrize('raw, ref, expected', [
    ('', '', ('careers', '')),
    ('LinkedIn', '', ('linkedin', '')),
    ('li', '', ('linkedin', '')),
    ('bdjobs.com', '', ('bdjobs', '')),
    ('fb', '', ('facebook', '')),
    ('referral', 'EMP-42', ('referral', 'EMP-42')),
    ('referral', '<script>x</script>', ('referral', 'scriptxscript')),
    ('newsletter', 'ignored', ('other', 'newsletter')),
    ('recruiter', '', ('other', 'recruiter')),
    ('talent_pool', '', ('other', 'talent_pool')),
    ('  <b>', '', ('other', 'b')),
])
def test_normalize_only_trusts_public_keys(raw, ref, expected):
    assert sources.normalize(raw, ref) == expected


def test_recruiter_choice_falls_back_and_drops_detail_for_named_channels():
    assert sources.for_recruiter('nonsense') == ('recruiter', '')
    assert sources.for_recruiter('linkedin', 'note') == ('linkedin', '')
    assert sources.for_recruiter('referral', ' Rahim  Uddin ') == ('referral', 'Rahim Uddin')


def test_choice_keys_fit_the_column():
    field = Resume._meta.get_field('source')
    assert all(len(key) <= field.max_length for key, _ in sources.CHOICES)
    assert {key for key, _ in field.choices} == set(sources.LABELS)


@pytest.mark.django_db
class TestCareersSource:
    def test_active_job_redirects_to_portal(self, client, sample_job):
        resp = _apply(client, sample_job)
        assert resp.status_code == 302
        assert '/portal/' in resp['Location']

    def test_cookie_is_set_on_careers_list(self, client, sample_job):
        response = client.get(reverse('core:careers') + '?src=bdjobs')
        assert sources.COOKIE in response.cookies
        assert response.cookies[sources.COOKIE]['httponly']


@pytest.mark.django_db
class TestRecruiterSource:
    def test_add_resume_defaults_to_recruiter(self, authenticated_client, sample_job):
        url = reverse('core:resume_create', kwargs={'job_slug': sample_job.slug})
        with patch('apps.core.tasks.screen_resume_task.delay'):
            authenticated_client.post(url, {'candidate_name': 'Rina Akter', 'file': _pdf()})
        assert Resume.objects.get(job=sample_job).source == 'recruiter'

    def test_add_resume_records_the_chosen_source(self, authenticated_client, sample_job):
        url = reverse('core:resume_create', kwargs={'job_slug': sample_job.slug})
        with patch('apps.core.tasks.screen_resume_task.delay'):
            authenticated_client.post(url, {'candidate_name': 'Rina Akter', 'file': _pdf(),
                                            'source': 'referral', 'source_detail': 'Karim'})
        resume = Resume.objects.get(job=sample_job)
        assert (resume.source, resume.source_detail) == ('referral', 'Karim')

    def test_add_resume_form_offers_only_recruiter_choices(self, authenticated_client, sample_job):
        url = reverse('core:resume_create', kwargs={'job_slug': sample_job.slug})
        html = authenticated_client.get(url).content.decode()
        assert 'value="referral"' in html
        assert 'value="talent_pool"' not in html
        assert 'value="careers"' not in html

    def test_bulk_upload_applies_one_source_to_every_file(self, authenticated_client, sample_job):
        url = reverse('core:resume_bulk_create', kwargs={'job_slug': sample_job.slug})
        with patch('apps.core.tasks.screen_resume_task.delay'):
            authenticated_client.post(url, {
                'files': [_pdf('a.pdf', b'%PDF-1.4 a'), _pdf('b.pdf', b'%PDF-1.4 b')],
                'source': 'other', 'source_detail': 'Job fair 2026',
            })
        rows = set(Resume.objects.filter(job=sample_job).values_list('source', 'source_detail'))
        assert rows == {('other', 'Job fair 2026')}

    def test_public_apply_redirects_to_portal(self, client, sample_job):
        resp = client.get(reverse('core:careers_apply', kwargs={'slug': sample_job.slug}))
        assert resp.status_code == 302
        assert '/portal/' in resp['Location']

    def test_csv_export_has_the_source(self, authenticated_client, sample_job):
        Resume.objects.create(job=sample_job, candidate_name='A', source='referral', source_detail='EMP-1')
        response = authenticated_client.get(reverse('core:job_export_csv', kwargs={'slug': sample_job.slug}))
        lines = b''.join(response.streaming_content).decode().splitlines()
        assert lines[0].endswith(',Source')
        assert lines[1].endswith('Referral · EMP-1')

    def test_detail_page_shows_the_source(self, authenticated_client, sample_job):
        resume = Resume.objects.create(job=sample_job, candidate_name='A', source='linkedin')
        html = authenticated_client.get(reverse('core:resume_detail', kwargs={'uuid': resume.uuid})).content.decode()
        assert 'LinkedIn' in html

    def test_job_page_lists_tracked_links(self, authenticated_client, sample_job):
        html = authenticated_client.get(reverse('core:job_detail', kwargs={'slug': sample_job.slug})).content.decode()
        assert f'/careers/{sample_job.slug}/?src=linkedin' in html
        assert f'/careers/{sample_job.slug}/?src=bdjobs' in html


@pytest.mark.django_db
class TestApiSource:
    def test_api_create_defaults_to_recruiter_and_accepts_a_choice(self, authenticated_client, sample_job):
        url = '/api/resumes/'
        with patch('apps.core.tasks.screen_resume_task.delay'):
            authenticated_client.post(url, {'job': sample_job.pk, 'candidate_name': 'Api One',
                                            'file': _pdf('one.pdf', b'%PDF-1.4 one')})
            authenticated_client.post(url, {'job': sample_job.pk, 'candidate_name': 'Api Two',
                                            'file': _pdf('two.pdf', b'%PDF-1.4 two'), 'source': 'bdjobs'},
                                      )
        got = dict(Resume.objects.filter(job=sample_job).values_list('candidate_name', 'source'))
        assert got == {'Api One': 'recruiter', 'Api Two': 'bdjobs'}

    def test_api_rejects_an_internal_source(self, authenticated_client, sample_job):
        with patch('apps.core.tasks.screen_resume_task.delay'):
            response = authenticated_client.post('/api/resumes/', {
                'job': sample_job.pk, 'candidate_name': 'Api', 'file': _pdf(), 'source': 'talent_pool'})
        assert response.status_code == 400


@pytest.mark.django_db
class TestSourceDashboard:
    def test_rows_count_progress_per_source(self, sample_job):
        Resume.objects.create(job=sample_job, candidate_name='A', source='linkedin', final_score=90,
                              recruiter_status='hired')
        Resume.objects.create(job=sample_job, candidate_name='B', source='linkedin', final_score=70,
                              recruiter_status='shortlisted')
        Resume.objects.create(job=sample_job, candidate_name='C', source='bdjobs')
        Resume.objects.create(job=sample_job, candidate_name='D', source='')
        resumes = Resume.objects.filter(job=sample_job)
        from apps.core.dashboard import furthest_stages
        rows = {r['key']: r for r in source_table(resumes, furthest_stages(resumes))}
        assert rows['linkedin']['candidates'] == 2
        assert rows['linkedin']['shortlisted'] == 2
        assert rows['linkedin']['hired'] == 1
        assert rows['linkedin']['hire_rate'] == 50
        assert rows['linkedin']['avg_score'] == 80
        assert rows['bdjobs']['avg_score'] is None
        assert rows['']['label'] == 'Unknown'
        assert list(rows)[0] == 'linkedin'

    def test_dashboard_renders_the_source_card(self, authenticated_client, sample_job):
        Resume.objects.create(job=sample_job, candidate_name='A', source='facebook')
        html = authenticated_client.get(reverse('core:dashboard')).content.decode()
        assert 'By source' in html
        assert 'Facebook' in html
