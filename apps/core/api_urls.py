"""
API URL routes for core app.
"""
from rest_framework.routers import DefaultRouter
from .api_views import JobViewSet, ResumeViewSet, WebhookViewSet

router = DefaultRouter()
router.register(r'jobs', JobViewSet, basename='job')
router.register(r'resumes', ResumeViewSet, basename='resume')
router.register(r'webhooks', WebhookViewSet, basename='webhook')

urlpatterns = router.urls
