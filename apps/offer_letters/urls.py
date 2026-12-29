from django.urls import path
from . import views

app_name = 'offer_letters'

urlpatterns = [
    path('templates/', views.template_list, name='template_list'),
    path('templates/create/', views.template_create, name='template_create'),
    path('templates/<int:pk>/edit/', views.template_edit, name='template_edit'),
    path('templates/<int:pk>/delete/', views.template_delete, name='template_delete'),

    path('create/<uuid:uuid>/', views.create, name='create'),
    path('<int:pk>/', views.detail, name='detail'),
    path('<int:pk>/send/', views.send_offer, name='send'),
    path('<int:pk>/withdraw/', views.withdraw, name='withdraw'),

    path('respond/<uuid:token>/', views.respond, name='respond'),

    path('resume/<uuid:uuid>/', views.list_for_resume, name='list_for_resume'),
]
