from django.urls import path

from . import views

app_name = 'candidate_portal'

urlpatterns = [
    path('', views.login_view, name='login'),
    path('verify/', views.verify_view, name='verify'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('application/<uuid:uuid>/', views.application_detail_view, name='application_detail'),
    path('logout/', views.logout_view, name='logout'),
]
