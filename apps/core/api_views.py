"""
Django REST Framework ViewSets for Job and Resume.
"""
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.db.models import Count, Prefetch, Q
from django.utils.decorators import method_decorator
from django_ratelimit.decorators import ratelimit
from drf_spectacular.utils import extend_schema, extend_schema_view

from .models import Job, Resume, Webhook
from .serializers import JobListSerializer, JobDetailSerializer, ResumeSerializer, WebhookSerializer


@extend_schema_view(
    list=extend_schema(tags=['Jobs'], summary='List jobs', operation_id='job_list'),
    create=extend_schema(tags=['Jobs'], summary='Create job', operation_id='job_create'),
    retrieve=extend_schema(tags=['Jobs'], summary='Get job', operation_id='job_read'),
    update=extend_schema(tags=['Jobs'], summary='Update job', operation_id='job_update'),
    partial_update=extend_schema(tags=['Jobs'], summary='Patch job', operation_id='job_partial_update'),
    destroy=extend_schema(tags=['Jobs'], summary='Delete job', operation_id='job_delete'),
)
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='list')
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='retrieve')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='POST', block=True), name='create')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PUT', block=True), name='update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PATCH', block=True), name='partial_update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='DELETE', block=True), name='destroy')
class JobViewSet(viewsets.ModelViewSet):
    queryset = Job.objects.all()
    permission_classes = [IsAuthenticated]
    
    def get_serializer_class(self):
        if self.action == 'list':
            return JobListSerializer
        return JobDetailSerializer
    
    def perform_create(self, serializer):
        # Record the creator (informational); single-company tool shares all data.
        job = serializer.save(owner=self.request.user)
        from apps.core.services import talent_match
        talent_match.on_job_saved(job, was_active=False)

    def perform_update(self, serializer):
        from apps.core.services import talent_match
        was_active = serializer.instance.status == 'active'
        job = serializer.save()
        talent_match.on_job_saved(job, was_active=was_active)

    def get_queryset(self):
        queryset = Job.objects.annotate(
            resume_count=Count('resumes', filter=Q(resumes__is_deleted=False))
        )
        if self.action != 'list':
            queryset = queryset.prefetch_related(
                Prefetch(
                    'resumes',
                    queryset=Resume.objects.filter(is_deleted=False).defer('raw_text'),
                    to_attr='_active_resumes',
                )
            )
        search = self.request.query_params.get('search', None)
        if search:
            queryset = queryset.filter(title__icontains=search)
        status_filter = self.request.query_params.get('status', None)
        if status_filter in ['active', 'draft', 'closed']:
            queryset = queryset.filter(status=status_filter)
        return queryset.order_by('-created_at')

    def perform_destroy(self, instance):
        from apps.core.status import close_open_steps_for_job
        close_open_steps_for_job(instance)
        instance.soft_delete()

    @extend_schema(tags=['Jobs'], summary='Restore job', operation_id='job_restore')
    @action(detail=True, methods=['post'])
    def restore(self, request, pk=None):
        try:
            job = Job.objects.all_with_deleted().get(pk=pk)
        except Job.DoesNotExist:
            raise NotFound(f"Job {pk} not found.")
        if job.owner_id and job.owner_id != request.user.pk and not request.user.is_superuser:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to restore this job.")
        job.restore()
        return Response({'status': 'restored'})


@extend_schema_view(
    list=extend_schema(tags=['Resumes'], summary='List resumes', operation_id='resume_list'),
    create=extend_schema(tags=['Resumes'], summary='Upload resume', operation_id='resume_create'),
    retrieve=extend_schema(tags=['Resumes'], summary='Get resume', operation_id='resume_read'),
    update=extend_schema(tags=['Resumes'], summary='Update resume', operation_id='resume_update'),
    partial_update=extend_schema(tags=['Resumes'], summary='Patch resume', operation_id='resume_partial_update'),
    destroy=extend_schema(tags=['Resumes'], summary='Delete resume', operation_id='resume_delete'),
)
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='list')
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='retrieve')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='POST', block=True), name='create')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PUT', block=True), name='update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PATCH', block=True), name='partial_update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='DELETE', block=True), name='destroy')
class ResumeViewSet(viewsets.ModelViewSet):
    queryset = Resume.objects.all()
    serializer_class = ResumeSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
        import os
        from rest_framework.exceptions import ValidationError
        from apps.core.services.screening_queue import queue_screening
        from apps.core.utils import compute_file_hash

        upload = serializer.validated_data.get('file')
        job = serializer.validated_data['job']
        # The same rule as the Add resume page: only an active job takes CVs.
        if job.status != 'active':
            raise ValidationError({'job': [f'This job is {job.get_status_display().lower()}, so it is not taking resumes.']})
        extra = {}
        if upload:
            file_hash = compute_file_hash(upload)
            if Resume.objects.filter(job=job, file_hash=file_hash).exists():
                raise ValidationError({'file': ['This resume file has already been submitted for this job.']})
            extra = {'file_hash': file_hash, 'file_name': upload.name[:255],
                     'file_type': os.path.splitext(upload.name)[1].lstrip('.').lower()}
        resume = serializer.save(screening_status='processing', **extra)
        queue_screening(resume.id)

    def get_queryset(self):
        queryset = Resume.objects.select_related('job')
        job_id = self.request.query_params.get('job', None)
        if job_id:
            if not str(job_id).isdecimal():
                return queryset.none()
            queryset = queryset.filter(job_id=job_id)
        tier = self.request.query_params.get('tier', None)
        if tier in ['top', 'mid', 'low']:
            queryset = queryset.filter(tier=tier)
        return queryset.order_by('-final_score', '-created_at')
    
    def perform_update(self, serializer):
        import os
        from rest_framework.exceptions import ValidationError
        from apps.core.utils import compute_file_hash

        instance = serializer.instance
        job = serializer.validated_data.get('job')
        # Its scores and forms belong to the job it applied for.
        if job is not None and job.pk != instance.job_id:
            raise ValidationError({'job': ['A resume cannot be moved to another job.']})
        upload = serializer.validated_data.get('file')
        extra = {}
        if upload:
            # A new CV is a new document, as on the Edit page: the old text and
            # hash go, and screening reads the file now attached.
            file_hash = compute_file_hash(upload)
            if Resume.objects.filter(job=instance.job, file_hash=file_hash).exclude(pk=instance.pk).exists():
                raise ValidationError({'file': ['This resume file has already been submitted for this job.']})
            extra = {'file_hash': file_hash, 'file_name': upload.name[:255], 'raw_text': '',
                     'file_type': os.path.splitext(upload.name)[1].lstrip('.').lower(),
                     'screening_status': 'processing'}
        before = instance.email
        resume = serializer.save(**extra)
        if upload:
            from apps.core.services.screening_queue import queue_screening
            queue_screening(resume.id)
        if (resume.email or '') != (before or ''):
            from apps.core.utils import revoke_candidate_links
            revoke_candidate_links(resume)

    def perform_destroy(self, instance):
        from apps.core.status import _close_open_steps
        _close_open_steps(instance)
        instance.soft_delete()


@extend_schema_view(
    list=extend_schema(tags=['Webhooks'], summary='List webhooks'),
    create=extend_schema(tags=['Webhooks'], summary='Create webhook'),
    retrieve=extend_schema(tags=['Webhooks'], summary='Get webhook'),
    update=extend_schema(tags=['Webhooks'], summary='Update webhook'),
    partial_update=extend_schema(tags=['Webhooks'], summary='Patch webhook'),
    destroy=extend_schema(tags=['Webhooks'], summary='Delete webhook'),
)
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='list')
@method_decorator(ratelimit(key='user_or_ip', rate='30/m', method='GET', block=True), name='retrieve')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='POST', block=True), name='create')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PUT', block=True), name='update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='PATCH', block=True), name='partial_update')
@method_decorator(ratelimit(key='user_or_ip', rate='10/m', method='DELETE', block=True), name='destroy')
class WebhookViewSet(viewsets.ModelViewSet):
    serializer_class = WebhookSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Webhook.objects.all()

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)
