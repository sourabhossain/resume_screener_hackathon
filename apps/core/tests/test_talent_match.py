from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.core.models import Job, Resume, TalentMatch
from apps.core.services import talent_match

SCREEN = 'apps.core.services.ai_screener.screen_resume'
DETECT = 'apps.core.services.ai_screener.detect_job_type_with_reason'


def _result(score=78, **extra):
    data = {
        'error': None, 'needs_review': False, 'candidate_name': 'Nadia Islam',
        'skills': ['Python', 'Django'], 'education': [], 'certifications': [], 'achievements': [],
        'experience_years': 4.0, 'matched_skills': ['Python', 'Django'], 'missing_skills': ['Kafka'],
        'skill_score': 80, 'experience_score': 75, 'education_score': 70, 'certification_score': 0,
        'achievement_score': 50, 'final_score': score, 'reasoning': 'Strong Python background.',
        'resume_text': 'must not be stored', 'job_description': 'must not be stored',
    }
    data.update(extra)
    return data


@pytest.fixture
def new_job(db, user):
    return Job.objects.create(owner=user, title='Backend Engineer', status='active',
                              description='We need a backend engineer with Python, Django and Kafka.',
                              required_skills=['Python', 'Django', 'Kafka'])


@pytest.fixture
def old_job(db, user):
    return Job.objects.create(owner=user, title='Python Developer', status='closed',
                              description='Python developer role')


def _past(job, name='Nadia Islam', email='nadia@example.com', score=72, skills=('Python', 'Django'), **extra):
    fields = dict(job=job, candidate_name=name, email=email, phone='+8801711000000', final_score=score,
                  screening_status='completed', skills=list(skills), raw_text=f'{name} CV text',
                  file_hash=f'hash-{name}-{job.pk}')
    fields.update(extra)
    return Resume.objects.create(**fields)


class TestOverlap:
    def test_required_skills_coverage(self, new_job):
        assert talent_match.overlap_score(new_job, ['python', 'Django ']) == pytest.approx(66.7)

    def test_partial_names_count_both_ways(self, new_job):
        new_job.required_skills = ['Apache Kafka', 'Python']
        assert talent_match.overlap_score(new_job, ['Kafka', 'Python 3']) == 100

    def test_falls_back_to_the_description(self, new_job):
        new_job.required_skills = []
        assert talent_match.overlap_score(new_job, ['Python', 'Django', 'Rust']) == 20

    def test_one_letter_and_non_text_skills_are_ignored(self, new_job):
        assert talent_match.overlap_score(new_job, ['C', None, 3]) == 0

    def test_no_overlap_is_zero(self, new_job):
        assert talent_match.overlap_score(new_job, ['Accounting']) == 0


@pytest.mark.django_db
class TestShortlist:
    def test_picks_good_past_candidates_from_other_jobs(self, new_job, old_job):
        pool = _past(old_job, score=72)
        top = _past(old_job, name='Top Person', email='top@example.com', score=88)
        _past(old_job, name='Rejected', email='r@example.com', score=40)
        _past(old_job, name='Hired', email='h@example.com', recruiter_status='hired')
        _past(old_job, name='Turned Down', email='td@example.com', recruiter_status='rejected')
        _past(old_job, name='Pulled Out', email='po@example.com', recruiter_status='withdrawn')
        _past(old_job, name='No Overlap', email='n@example.com', skills=['Accounting'])
        _past(old_job, name='No Text', email='t@example.com', raw_text='')
        _past(old_job, name='Unscreened', email='u@example.com', screening_status='failed')
        _past(new_job, name='Same Job', email='same@example.com')
        picked = [r for r, _ in talent_match.shortlist(new_job)]
        assert set(picked) == {pool, top}
        assert picked[0] == top

    def test_skips_people_already_in_this_job(self, new_job, old_job):
        _past(old_job, email='Nadia@Example.com')
        _past(new_job, name='Applied Here', email='nadia@example.com', score=None)
        assert talent_match.shortlist(new_job) == []

    def test_skips_a_file_already_in_this_job(self, new_job, old_job):
        earlier = _past(old_job, email='')
        Resume.objects.create(job=new_job, candidate_name='Same CV', file_hash=earlier.file_hash)
        assert talent_match.shortlist(new_job) == []

    def test_one_row_per_person(self, new_job, old_job, user):
        third = Job.objects.create(owner=user, title='Django Dev', status='closed', description='x')
        _past(old_job, score=70)
        better = _past(third, score=85, skills=['Python', 'Django', 'Kafka'])
        assert [r for r, _ in talent_match.shortlist(new_job)] == [better]

    def test_old_cvs_and_deleted_ones_are_left_out(self, new_job, old_job):
        stale = _past(old_job)
        Resume.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(days=400))
        gone = _past(old_job, name='Gone', email='g@example.com')
        gone.soft_delete()
        assert talent_match.shortlist(new_job) == []

    def test_deleted_job_hides_its_candidates(self, new_job, old_job):
        _past(old_job)
        old_job.soft_delete()
        assert talent_match.shortlist(new_job) == []

    def test_a_person_already_matched_through_another_cv_is_not_suggested_again(self, new_job, old_job, user):
        third = Job.objects.create(owner=user, title='Django Dev', status='closed', description='x')
        first = _past(old_job, score=70)
        TalentMatch.objects.create(job=new_job, resume=first)
        _past(third, score=95, skills=['Python', 'Django', 'Kafka'])
        assert talent_match.shortlist(new_job) == []

    def test_limit_and_known_matches(self, new_job, old_job):
        people = [_past(old_job, name=f'P{i}', email=f'p{i}@example.com', score=60 + i) for i in range(5)]
        TalentMatch.objects.create(job=new_job, resume=people[4])
        picked = [r for r, _ in talent_match.shortlist(new_job, limit=2)]
        assert picked == [people[3], people[2]]


@pytest.mark.django_db
class TestMatchingTask:
    def test_scores_each_candidate_once_against_the_job(self, new_job, old_job):
        earlier = _past(old_job)
        with patch(DETECT, return_value=('software_engineering', '')) as detect, \
                patch(SCREEN, return_value=_result()) as screen:
            from apps.core.tasks import find_talent_matches_task
            find_talent_matches_task.delay(new_job.pk)
        detect.assert_called_once()
        assert screen.call_args.kwargs['job_type'] == 'software_engineering'
        assert screen.call_args.args[0] == earlier.raw_text
        match = TalentMatch.objects.get(job=new_job)
        assert match.status == TalentMatch.COMPLETED
        assert match.final_score == 78
        assert match.matched_skills == ['Python', 'Django']
        assert 'resume_text' not in match.result and 'job_description' not in match.result

    def test_unclear_job_marks_matches_failed_with_the_reason(self, new_job, old_job):
        _past(old_job)
        with patch(DETECT, return_value=(None, 'Too vague.')), patch(SCREEN) as screen:
            from apps.core.tasks import find_talent_matches_task
            find_talent_matches_task.delay(new_job.pk)
        screen.assert_not_called()
        match = TalentMatch.objects.get(job=new_job)
        assert (match.status, match.error) == (TalentMatch.FAILED, 'Too vague.')

    def test_screening_error_is_recorded(self, new_job, old_job):
        _past(old_job)
        with patch(DETECT, return_value=('software_engineering', '')), \
                patch(SCREEN, return_value={'error': 'model down'}):
            from apps.core.tasks import find_talent_matches_task
            find_talent_matches_task.delay(new_job.pk)
        match = TalentMatch.objects.get(job=new_job)
        assert (match.status, match.error) == (TalentMatch.FAILED, 'model down')

    def test_refresh_retries_failed_and_stuck_matches_only(self, new_job, old_job):
        a = _past(old_job, name='A', email='a@example.com')
        b = _past(old_job, name='B', email='b@example.com')
        c = _past(old_job, name='C', email='c@example.com')
        failed = TalentMatch.objects.create(job=new_job, resume=a, status=TalentMatch.FAILED, error='x')
        stuck = TalentMatch.objects.create(job=new_job, resume=b, status=TalentMatch.PROCESSING)
        TalentMatch.objects.filter(pk=stuck.pk).update(updated_at=timezone.now() - timedelta(hours=1))
        busy = TalentMatch.objects.create(job=new_job, resume=c, status=TalentMatch.PROCESSING)
        retried = {m.pk for m in talent_match.find_matches(new_job)}
        assert retried == {failed.pk, stuck.pk}
        busy.refresh_from_db()
        assert busy.status == TalentMatch.PROCESSING

    def test_detection_outage_retries_before_creating_rows(self, new_job, old_job):
        from apps.core.services.ai_screener import JobTypeDetectionError
        from apps.core.tasks import find_talent_matches_task
        _past(old_job)
        with patch(DETECT, side_effect=JobTypeDetectionError('down')), \
                patch.object(find_talent_matches_task, 'retry', side_effect=RuntimeError('retry')):
            with pytest.raises(RuntimeError):
                find_talent_matches_task(new_job.pk)
        assert not TalentMatch.objects.filter(job=new_job).exists()
        with patch(DETECT, return_value=('software_engineering', '')), patch(SCREEN, return_value=_result()):
            find_talent_matches_task.delay(new_job.pk)
        assert TalentMatch.objects.get(job=new_job).status == TalentMatch.COMPLETED

    def test_queue_outage_marks_matches_failed_not_stuck(self, new_job, old_job):
        _past(old_job)
        with patch(DETECT, return_value=('software_engineering', '')), \
                patch('apps.core.tasks.screen_talent_match_task.delay', side_effect=OSError('broker down')):
            from apps.core.tasks import find_talent_matches_task
            find_talent_matches_task.delay(new_job.pk)
        assert TalentMatch.objects.get(job=new_job).status == TalentMatch.FAILED

    def test_no_candidates_means_no_llm_call(self, new_job):
        with patch(DETECT) as detect:
            from apps.core.tasks import find_talent_matches_task
            find_talent_matches_task.delay(new_job.pk)
        detect.assert_not_called()

    def test_scoring_does_not_undo_a_dismissal(self, new_job, old_job, user):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job))
        stale = TalentMatch.objects.get(pk=match.pk)
        talent_match.set_dismissed(match, user, True)
        talent_match.record_result(stale, _result())
        match.refresh_from_db()
        assert match.dismissed_at is not None and match.status == TalentMatch.COMPLETED

    def test_garbage_score_fails_cleanly(self, new_job, old_job):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job))
        talent_match.record_result(match, _result(score='n/a'))
        match.refresh_from_db()
        assert match.status == TalentMatch.FAILED

    def test_deleted_application_is_not_scored(self, new_job, old_job):
        earlier = _past(old_job)
        match = TalentMatch.objects.create(job=new_job, resume=earlier)
        earlier.soft_delete()
        with patch(SCREEN) as screen:
            from apps.core.tasks import screen_talent_match_task
            screen_talent_match_task.delay(match.pk, 'software_engineering')
        screen.assert_not_called()
        match.refresh_from_db()
        assert match.status == TalentMatch.FAILED

    def test_completed_match_is_not_rescored(self, new_job, old_job):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED)
        with patch(SCREEN) as screen:
            from apps.core.tasks import screen_talent_match_task
            screen_talent_match_task.delay(match.pk, 'software_engineering')
        screen.assert_not_called()


@pytest.mark.django_db
class TestActivation:
    def test_creating_an_active_job_schedules_matching(self, authenticated_client, django_capture_on_commit_callbacks):
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            authenticated_client.post(reverse('core:job_create'), {
                'title': 'Data Engineer', 'description': 'Python and Spark', 'status': 'active'})
        job = Job.objects.get(title='Data Engineer')
        delay.assert_called_once_with(job.pk)

    def test_draft_to_active_schedules_but_a_later_edit_does_not(self, sample_job, django_capture_on_commit_callbacks):
        sample_job.status = 'draft'
        sample_job.save()
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            sample_job.status = 'active'
            talent_match.on_job_saved(sample_job, was_active=False)
            talent_match.on_job_saved(sample_job, was_active=True)
        assert delay.call_count == 1

    def test_existing_matches_or_switch_off_stop_the_automatic_run(self, new_job, old_job,
                                                                    django_capture_on_commit_callbacks):
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            with override_settings(TALENT_MATCH={'AUTO_ON_ACTIVATE': False}):
                assert talent_match.schedule(new_job) is False
            TalentMatch.objects.create(job=new_job, resume=_past(old_job))
            assert talent_match.schedule(new_job) is False
            assert talent_match.schedule(new_job, force=True) is True
        assert delay.call_count == 1

    def test_no_description_no_run(self, new_job):
        new_job.description = ''
        assert talent_match.schedule(new_job, force=True) is False

    def test_api_activation_schedules(self, authenticated_client, sample_job, django_capture_on_commit_callbacks):
        sample_job.status = 'draft'
        sample_job.save()
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            authenticated_client.patch(f'/api/jobs/{sample_job.pk}/', {'status': 'active'},
                                       content_type='application/json')
        delay.assert_called_once_with(sample_job.pk)


@pytest.mark.django_db
class TestAddToPipeline:
    def _match(self, new_job, earlier, **extra):
        fields = dict(job=new_job, resume=earlier, status=TalentMatch.COMPLETED, final_score=78,
                      result={k: v for k, v in _result().items() if k in talent_match.RESULT_KEYS})
        fields.update(extra)
        return TalentMatch.objects.create(**fields)

    def test_creates_a_screened_candidate_in_the_new_job(self, new_job, old_job, user):
        earlier = _past(old_job)
        earlier.file = SimpleUploadedFile('nadia.pdf', b'%PDF-1.4 nadia')
        earlier.save()
        match = self._match(new_job, earlier)
        resume = talent_match.add_to_pipeline(match.pk, user)
        resume.refresh_from_db()
        assert resume.job == new_job
        assert (resume.source, resume.source_detail) == ('talent_pool', 'Python Developer')
        assert resume.screening_status == 'completed'
        assert resume.final_score == 78
        assert resume.recommendation == 'talent_pool'
        assert resume.matched_skills == ['Python', 'Django']
        assert resume.raw_text == earlier.raw_text
        assert resume.file.name != earlier.file.name
        with resume.file.open('rb') as fh:
            assert fh.read() == b'%PDF-1.4 nadia'
        match.refresh_from_db()
        assert (match.added_resume, match.added_by) == (resume, user)
        earlier.refresh_from_db()
        assert earlier.job == old_job and earlier.recruiter_status == 'new'

    def test_a_second_click_returns_the_same_candidate(self, new_job, old_job, user):
        match = self._match(new_job, _past(old_job))
        first = talent_match.add_to_pipeline(match.pk, user)
        assert talent_match.add_to_pipeline(match.pk, user) == first
        assert Resume.objects.filter(job=new_job).count() == 1

    def test_refuses_someone_already_in_the_job(self, new_job, old_job, user):
        match = self._match(new_job, _past(old_job))
        Resume.objects.create(job=new_job, candidate_name='Applied', email='NADIA@example.com')
        with pytest.raises(talent_match.TalentMatchError):
            talent_match.add_to_pipeline(match.pk, user)

    def test_refuses_an_unscored_match_or_a_closed_job(self, new_job, old_job, user):
        match = self._match(new_job, _past(old_job), status=TalentMatch.PENDING)
        with pytest.raises(talent_match.TalentMatchError):
            talent_match.add_to_pipeline(match.pk, user)
        match.status = TalentMatch.COMPLETED
        match.save()
        new_job.status = 'closed'
        new_job.save()
        with pytest.raises(talent_match.TalentMatchError):
            talent_match.add_to_pipeline(match.pk, user)

    def test_refuses_a_deleted_earlier_application(self, new_job, old_job, user):
        earlier = _past(old_job)
        match = self._match(new_job, earlier)
        earlier.soft_delete()
        with pytest.raises(talent_match.TalentMatchError):
            talent_match.add_to_pipeline(match.pk, user)
        assert not Resume.objects.filter(job=new_job).exists()

    def test_missing_file_still_adds_the_candidate(self, new_job, old_job, user):
        earlier = _past(old_job)
        Resume.objects.filter(pk=earlier.pk).update(file='resumes/does-not-exist.pdf')
        match = self._match(new_job, Resume.objects.get(pk=earlier.pk))
        resume = talent_match.add_to_pipeline(match.pk, user)
        assert not resume.file

    def test_bad_result_falls_back_to_a_fresh_screening(self, new_job, old_job, user):
        match = self._match(new_job, _past(old_job), result={})
        with patch('apps.core.services.resume_service.ResumeService.apply_screening_result',
                   side_effect=ValueError('bad')), \
                patch('apps.core.tasks.screen_resume_task.delay') as delay:
            resume = talent_match.add_to_pipeline(match.pk, user)
        delay.assert_called_once_with(resume.pk)


@pytest.mark.django_db
class TestViews:
    def test_login_required(self, client, new_job):
        response = client.get(reverse('core:talent_matches', kwargs={'slug': new_job.slug}))
        assert response.status_code == 302 and '/login' in response.url

    def test_tabs_split_matches(self, authenticated_client, new_job, old_job):
        good = TalentMatch.objects.create(job=new_job, resume=_past(old_job, name='Good', email='g@x.com'),
                                          status=TalentMatch.COMPLETED, final_score=82)
        low = TalentMatch.objects.create(job=new_job, resume=_past(old_job, name='Low', email='l@x.com'),
                                         status=TalentMatch.COMPLETED, final_score=45)
        running = TalentMatch.objects.create(job=new_job, resume=_past(old_job, name='Run', email='r@x.com'))
        gone = TalentMatch.objects.create(job=new_job, resume=_past(old_job, name='Gone', email='d@x.com'),
                                          status=TalentMatch.COMPLETED, final_score=90, dismissed_at=timezone.now())
        url = reverse('core:talent_matches', kwargs={'slug': new_job.slug})
        response = authenticated_client.get(url)
        assert response.context['matches'] == [good, running]
        assert response.context['running'] is True
        html = response.content.decode()
        assert 'hx-trigger="every 5s"' in html
        assert '<div id="talent-match-list" aria-live="polite">' in html
        assert 'id="talent-match-poller" hidden' in html
        assert authenticated_client.get(url, {'view': 'lower'}).context['matches'] == [low]
        assert authenticated_client.get(url, {'view': 'dismissed'}).context['matches'] == [gone]
        assert authenticated_client.get(url, {'view': 'bogus'}).context['view'] == 'suggested'

    def test_tab_links_avoid_ad_blocker_patterns(self, authenticated_client, new_job, old_job):
        import re
        added = TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED,
                                           final_score=70)
        added.added_resume = Resume.objects.create(job=new_job, candidate_name='Copied', email='copy@x.com')
        added.save()
        url = reverse('core:talent_matches', kwargs={'slug': new_job.slug})
        html = authenticated_client.get(url).content.decode()
        assert not re.search(r'[?&=/]ad', ''.join(re.findall(r'\?view=[\w-]+', html)))
        assert authenticated_client.get(url, {'view': 'pipeline'}).context['matches'] == [added]

    def test_partial_returns_only_the_list(self, authenticated_client, new_job):
        url = reverse('core:talent_matches', kwargs={'slug': new_job.slug})
        html = authenticated_client.get(url, {'partial': '1'}).content.decode()
        assert html.lstrip().startswith('<div id="talent-match-list"')
        assert 'hx-trigger' not in html

    def test_add_view(self, authenticated_client, new_job, old_job):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED,
                                           final_score=78, result={'final_score': 78, 'skills': []})
        response = authenticated_client.post(reverse('core:talent_match_add', kwargs={'pk': match.pk}),
                                             {'view': 'suggested'})
        assert response.status_code == 302 and response.url.endswith('?view=suggested')
        assert Resume.objects.filter(job=new_job, source='talent_pool').count() == 1

    def test_add_view_rejects_get(self, authenticated_client, new_job, old_job):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED)
        assert authenticated_client.get(reverse('core:talent_match_add', kwargs={'pk': match.pk})).status_code == 405

    def test_dismiss_and_restore(self, authenticated_client, new_job, old_job, user):
        match = TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED)
        url = reverse('core:talent_match_dismiss', kwargs={'pk': match.pk})
        authenticated_client.post(url)
        match.refresh_from_db()
        assert match.dismissed_at and match.dismissed_by == user
        authenticated_client.post(url, {'restore': '1'})
        match.refresh_from_db()
        assert match.dismissed_at is None and match.dismissed_by is None

    def test_refresh_queues_matching(self, authenticated_client, new_job, django_capture_on_commit_callbacks):
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            authenticated_client.post(reverse('core:talent_match_refresh', kwargs={'slug': new_job.slug}))
        delay.assert_called_once_with(new_job.pk)

    def test_refresh_is_rate_limited(self, authenticated_client, new_job, django_capture_on_commit_callbacks):
        url = reverse('core:talent_match_refresh', kwargs={'slug': new_job.slug})
        with patch('apps.core.tasks.find_talent_matches_task.delay') as delay, \
                django_capture_on_commit_callbacks(execute=True):
            for _ in range(12):
                authenticated_client.post(url)
        assert delay.call_count == 10

    def test_job_page_shows_the_suggestion_count(self, authenticated_client, new_job, old_job):
        TalentMatch.objects.create(job=new_job, resume=_past(old_job), status=TalentMatch.COMPLETED, final_score=81)
        html = authenticated_client.get(reverse('core:job_detail', kwargs={'slug': new_job.slug})).content.decode()
        assert 'Past candidates who may fit' in html
        assert '1 candidate from earlier jobs scored 60 or more' in html

    def test_draft_job_without_matches_has_no_card(self, authenticated_client, new_job):
        new_job.status = 'draft'
        new_job.save()
        html = authenticated_client.get(reverse('core:job_detail', kwargs={'slug': new_job.slug})).content.decode()
        assert 'Past candidates who may fit' not in html
