from django.urls import path
from . import views

app_name = 'rbac'

urlpatterns = [
    path('roles/', views.role_list, name='role_list'),
    path('roles/create/', views.role_create, name='role_create'),
    path('roles/<int:pk>/edit/', views.role_edit, name='role_edit'),
    path('roles/<int:pk>/delete/', views.role_delete, name='role_delete'),
    path('user-roles/', views.user_role_list, name='user_roles'),
    path('user-roles/<int:pk>/assign/', views.user_role_assign, name='user_role_assign'),
]
