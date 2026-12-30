from django.urls import path
from . import views

app_name = 'interviews'

urlpatterns = [
    path('resumes/<uuid:resume_uuid>/interviews/create/', views.interview_create, name='create'),
    path('interviews/<int:pk>/', views.interview_detail, name='detail'),
    path('interviews/<int:pk>/delete/', views.interview_delete, name='delete'),
    path('interviews/<int:pk>/status/', views.interview_status, name='status'),
    path('interviews/<int:pk>/reschedule/', views.interview_reschedule, name='reschedule'),
    path('interviews/<int:pk>/delivery/', views.interview_delivery, name='delivery'),
    path('interviews/evaluations/<uuid:token>/delete/', views.evaluation_delete, name='evaluation_delete'),
    path('interviews/evaluations/<uuid:token>/renew/', views.evaluation_renew, name='evaluation_renew'),
    path('interviews/evaluations/<uuid:token>/resend/', views.evaluation_resend, name='evaluation_resend'),
    path('interviews/<int:pk>/candidate-email/', views.candidate_resend, name='candidate_resend'),

    path('jobs/<slug:job_slug>/rank-report/', views.rank_report, name='rank_report'),
    path('jobs/<slug:job_slug>/scorecards/', views.scorecard_list, name='scorecard_list'),
    path('jobs/<slug:job_slug>/scorecards/create/', views.scorecard_create, name='scorecard_create'),
    path('scorecards/<int:pk>/edit/', views.scorecard_edit, name='scorecard_edit'),
    path('scorecards/<int:pk>/delete/', views.scorecard_delete, name='scorecard_delete'),

    # Public — no login
    path('evaluate/<uuid:token>/', views.evaluate, name='evaluate'),
    path('evaluate/<uuid:token>/done/', views.evaluate_done, name='evaluate_done'),
    path('evaluate/<uuid:token>/cv/', views.evaluation_cv, name='evaluation_cv'),
    path('schedule/<uuid:token>/', views.self_schedule, name='self_schedule'),
]
