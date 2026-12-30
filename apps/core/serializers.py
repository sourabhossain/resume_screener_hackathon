"""
Django REST Framework Serializers for Job and Resume.
"""
from django import forms as dj_forms
from rest_framework import serializers

from .forms import FileValidationMixin
from . import sources
from .models import Job, Resume, Webhook



class ResumeSerializer(serializers.ModelSerializer):
    """Serializer for Resume with computed display fields."""
    source = serializers.ChoiceField(choices=sources.CHOICES, required=False, allow_blank=True)
    source_detail = serializers.CharField(max_length=100, required=False, allow_blank=True)

    tier_display = serializers.CharField(source='get_tier_display', read_only=True)
    recommendation_display = serializers.CharField(source='get_recommendation_display', read_only=True)
    screening_status_display = serializers.CharField(source='get_screening_status_display', read_only=True)
    verification_status_display = serializers.CharField(source='get_verification_status_display', read_only=True)

    # Read-only here: scores are the model's, or a person's through the edit
    # page, which records who changed them. The API has no such audit trail.
    experience_score = serializers.FloatField(read_only=True)
    education_score = serializers.FloatField(read_only=True)
    skills_score = serializers.FloatField(read_only=True)
    certification_score = serializers.FloatField(read_only=True)
    final_score = serializers.FloatField(read_only=True)

    class Meta:
        model = Resume
        fields = [
            'id', 'job', 'candidate_name', 'email', 'phone',
            'file', 'file_name', 'file_type',
            'tier', 'tier_display', 'recommendation', 'recommendation_display',
            'screening_status', 'screening_status_display',
            'experience_score', 'education_score', 'skills_score',
            'certification_score', 'achievement_score', 'final_score',
            'matched_skills', 'missing_skills', 'skills', 'education', 'certifications',
            'achievements',
            'reasoning',
            'extracted_links', 'verification_results', 'verification_status',
            'verification_status_display', 'verification_score', 'verified_at',
            'source', 'source_detail',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'file_name', 'file_type', 'created_at', 'updated_at',
            'tier', 'tier_display', 'recommendation', 'recommendation_display',
            'screening_status', 'screening_status_display',
            'achievement_score', 'skills', 'education', 'certifications', 'achievements',
            'matched_skills', 'missing_skills', 'reasoning',
            'extracted_links', 'verification_results', 'verification_status',
            'verification_status_display', 'verification_score', 'verified_at',
        ]


    def validate_file(self, upload):
        """The same type, size and content checks as the upload pages."""
        try:
            return FileValidationMixin().validate_resume_file(upload)
        except dj_forms.ValidationError as exc:
            raise serializers.ValidationError(exc.messages)

    def validate_candidate_name(self, value):
        from .form_utils import clean_person_text
        try:
            return clean_person_text(value, required=True)
        except dj_forms.ValidationError as exc:
            raise serializers.ValidationError(exc.messages)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if 'source' in attrs and self.instance is not None and attrs['source'] == self.instance.source:
            attrs['source_detail'] = sources.clean_detail(attrs.get('source_detail', self.instance.source_detail))
        elif 'source' in attrs:
            if attrs['source'] not in dict(sources.RECRUITER_CHOICES):
                raise serializers.ValidationError({'source': ['This source cannot be set through the API.']})
            attrs['source'], attrs['source_detail'] = sources.for_recruiter(
                attrs['source'], attrs.get('source_detail', ''))
        elif 'source_detail' in attrs:
            attrs['source_detail'] = sources.clean_detail(attrs['source_detail'])
        elif self.instance is None:
            attrs['source'] = sources.RECRUITER
        return attrs


class JobListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for job listings."""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    resume_count = serializers.IntegerField(read_only=True)  # Expects annotation from viewset
    
    class Meta:
        model = Job
        fields = [
            'id', 'title', 'status', 'status_display',
            'posted_date', 'closing_date', 'resume_count', 'created_at'
        ]


class JobDetailSerializer(serializers.ModelSerializer):
    """Full serializer for job details with resumes."""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    resumes = ResumeSerializer(many=True, read_only=True, source='_active_resumes')
    resume_count = serializers.IntegerField(read_only=True)  # Uses annotation from viewset
    
    class Meta:
        model = Job
        fields = [
            'id', 'title', 'description', 'status', 'status_display',
            'posted_date', 'closing_date',
            'file', 'file_name', 'file_type',
            'required_skills', 'required_experience', 'required_education',
            'resume_count', 'resumes',
            'created_at', 'updated_at'
        ]
        # The job form has no file: an upload here would skip every check the
        # upload pages make.
        read_only_fields = ['id', 'file', 'file_name', 'file_type', 'created_at', 'updated_at']

    def validate_title(self, value):
        from .form_utils import clean_label_text
        try:
            return clean_label_text(value, required=True)
        except dj_forms.ValidationError as exc:
            raise serializers.ValidationError(exc.messages)



class WebhookSerializer(serializers.ModelSerializer):
    class Meta:
        model = Webhook
        fields = ['id', 'name', 'url', 'secret', 'events', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']
        extra_kwargs = {'secret': {'write_only': True}}
