"""
URL patterns for the core app.
"""
from django.urls import path
from . import views

app_name = 'core'

urlpatterns = [
    # Dashboard
    path('', views.dashboard, name='dashboard'),
    path('activity/', views.activity_feed, name='activity_feed'),
    path('analytics/', views.analytics_view, name='analytics'),
    path('health/', views.health_check, name='health_check'),

    # Public candidate (careers) pages — no login required
    path('careers/', views.careers_list, name='careers'),
    path('careers/<slug:slug>/', views.careers_apply, name='careers_apply'),
    path('careers/<slug:slug>/thank-you/', views.careers_thanks, name='careers_thanks'),

    # Job URLs — public-facing identifier is the slug, not the numeric id
    path('jobs/', views.job_list, name='job_list'),
    path('jobs/create/', views.job_create, name='job_create'),
    # AI drafting: start, then poll. Kept above the <slug:slug> job routes so
    # 'description' is never read as a job slug.
    path('jobs/description/draft/', views.job_description_draft,
         name='job_description_draft'),
    path('jobs/description/draft/<str:token>/',
         views.job_description_draft_status,
         name='job_description_draft_status'),
    path('jobs/<slug:slug>/', views.job_detail, name='job_detail'),
    path('jobs/<slug:slug>/edit/', views.job_edit, name='job_edit'),
    path('jobs/<slug:slug>/delete/', views.job_delete, name='job_delete'),
    path('jobs/<slug:slug>/talent-matches/', views.talent_matches, name='talent_matches'),
    path('jobs/<slug:slug>/talent-matches/refresh/', views.talent_match_refresh, name='talent_match_refresh'),
    path('talent-matches/<int:pk>/add/', views.talent_match_add, name='talent_match_add'),
    path('talent-matches/<int:pk>/dismiss/', views.talent_match_dismiss, name='talent_match_dismiss'),

    # Resume URLs — opaque uuid instead of the numeric id
    path('jobs/<slug:job_slug>/resumes/search/', views.pipeline_search, name='pipeline_search'),
    path('jobs/<slug:job_slug>/resumes/poll/', views.pipeline_poll, name='pipeline_poll'),
    path('jobs/<slug:job_slug>/resumes/suggestions/', views.pipeline_suggestions, name='pipeline_suggestions'),
    path('jobs/<slug:job_slug>/resumes/add/', views.resume_create, name='resume_create'),
    path('jobs/<slug:job_slug>/resumes/bulk/', views.resume_bulk_create, name='resume_bulk_create'),
    path('jobs/<slug:slug>/resumes/bulk-status/', views.resume_bulk_status_update, name='resume_bulk_status_update'),
    path('resumes/<uuid:uuid>/', views.resume_detail, name='resume_detail'),
    path('resumes/<uuid:uuid>/edit/', views.resume_edit, name='resume_edit'),
    path('resumes/<uuid:uuid>/delete/', views.resume_delete, name='resume_delete'),
    path('resumes/<uuid:uuid>/rescreen/', views.resume_rescreen, name='resume_rescreen'),
    path('resumes/<uuid:uuid>/status/', views.resume_status_fragment, name='resume_status_fragment'),
    path('resumes/<uuid:uuid>/row/', views.resume_row_fragment, name='resume_row_fragment'),

    # Resume notes
    path('resumes/<uuid:uuid>/notes/add/', views.resume_note_add, name='resume_note_add'),
    path('resumes/<uuid:uuid>/notes/<int:note_id>/delete/', views.resume_note_delete, name='resume_note_delete'),

    # Recruiter status update
    path('resumes/<uuid:uuid>/status-update/', views.resume_status_update, name='resume_status_update'),
    path('resumes/<uuid:uuid>/seen-update/', views.resume_seen_update, name='resume_seen_update'),
    # Re-rendered after a status change; see views.resume_forms.
    path('resumes/<uuid:uuid>/forms/', views.resume_forms, name='resume_forms'),
    path('resumes/<uuid:uuid>/onboarding/', views.resume_onboarding_toggle, name='resume_onboarding_toggle'),
    path('resumes/<uuid:uuid>/rejection-email/', views.resume_rejection_send, name='resume_rejection_send'),

    # Talent pool
    path('talent-pool/', views.talent_pool, name='talent_pool'),

    # Needs review — detector could not confidently assign a job family
    path('needs-review/', views.needs_review_list, name='needs_review'),

    # Screening failed — bulk re-screen
    path('screening-failed/', views.screening_failed_list, name='screening_failed'),
    path('screening-failed/rescreen/', views.screening_rescreen_bulk, name='screening_rescreen_bulk'),

    # Exports
    path('jobs/<slug:slug>/export/', views.job_export_csv, name='job_export_csv'),
    path('jobs/<slug:slug>/ranking.xlsx', views.job_ranking_xlsx, name='job_ranking_xlsx'),
    path('resumes/<uuid:uuid>/report.pdf', views.resume_pdf_report, name='resume_pdf_report'),

    # Bulk CV download (streaming ZIP)
    path('jobs/<slug:slug>/resumes/download/', views.download_resumes_zip, name='download_resumes_zip'),

    # Email templates
    path('email-templates/', views.email_template_list, name='email_template_list'),
    path('email-templates/create/', views.email_template_create, name='email_template_create'),
    path('email-templates/<int:pk>/edit/', views.email_template_edit, name='email_template_edit'),
    path('email-templates/<int:pk>/delete/', views.email_template_delete, name='email_template_delete'),

    # Workflow automation
    path('workflows/', views.workflow_rule_list, name='workflow_rule_list'),
    path('workflows/create/', views.workflow_rule_create, name='workflow_rule_create'),
    path('workflows/<int:pk>/toggle/', views.workflow_rule_toggle, name='workflow_rule_toggle'),
    path('workflows/<int:pk>/delete/', views.workflow_rule_delete, name='workflow_rule_delete'),

    # User management — superuser only
    path('users/', views.user_list, name='user_list'),
    path('users/create/', views.user_create, name='user_create'),
    path('users/<int:pk>/edit/', views.user_edit, name='user_edit'),
    path('users/<int:pk>/password/', views.user_change_password, name='user_change_password'),
    path('users/<int:pk>/toggle/', views.user_toggle_active, name='user_toggle_active'),
]
