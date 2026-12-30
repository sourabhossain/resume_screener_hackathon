from django.urls import path

from . import views

app_name = 'candidate_portal'

urlpatterns = [
    path('', views.login_view, name='login'),
    path('verify/', views.verify_view, name='verify'),
    path('profile/setup/', views.profile_setup_view, name='profile_setup'),
    path('profile/', views.profile_view, name='profile'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('apply/<slug:slug>/', views.apply_view, name='apply'),
    path('application/<uuid:uuid>/', views.application_detail_view, name='application_detail'),
    path('application/<uuid:uuid>/eif/', views.eif_entry_view, name='eif_entry'),
    path('application/<uuid:uuid>/assessment/', views.assessment_entry_view, name='assessment_entry'),
    path('application/<uuid:uuid>/offer/<int:pk>/', views.offer_view, name='offer_view'),
    path('application/<uuid:uuid>/withdraw/', views.withdraw_view, name='withdraw'),
    path('application/<uuid:uuid>/update-resume/', views.update_resume_view, name='update_resume'),
    path('logout/', views.logout_view, name='logout'),
]
