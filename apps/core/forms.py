import os

from django import forms

from apps.sei_assessment import instruments as sei_instruments

from .form_utils import (AriaInvalidMixin, clean_applicant_name, clean_label_text, clean_person_text,
                         clean_phone_text)
from . import sources
from .models import Job, Resume


class FileValidationMixin:
    """
    Mixin for file upload validation (PDF, DOCX).
    Validates file extension, size, and magic bytes.
    """
    
    ALLOWED_EXTENSIONS = ['pdf', 'docx']
    MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB
    MAGIC_BYTES = {
        'pdf': b'%PDF',
        'docx': b'PK\x03\x04',
    }
    
    def validate_resume_file(self, file):
        """Validate file type, size, and content (magic byte check)."""
        if not file:
            return file
        
        # Check file size
        if file.size > self.MAX_FILE_SIZE:
            raise forms.ValidationError('File size must be under 5MB.')
        
        # Check extension using os.path.splitext to handle multi-dot filenames safely
        _, raw_ext = os.path.splitext(file.name)
        ext = raw_ext.lstrip('.').lower()
        if ext not in self.ALLOWED_EXTENSIONS:
            raise forms.ValidationError('Invalid file type. Allowed: PDF or DOCX only.')
        
        # Check magic bytes
        file.seek(0)
        header = file.read(8)
        file.seek(0)
        
        expected_magic = self.MAGIC_BYTES.get(ext)
        if expected_magic and not header.startswith(expected_magic):
            raise forms.ValidationError(
                f'File content does not match {ext.upper()} format. Please upload a valid file.'
            )

        if ext == 'docx':
            from apps.core.services.document_extractor import DocumentExtractor
            if not DocumentExtractor.docx_archive_is_safe(file):
                raise forms.ValidationError(
                    'This Word file could not be opened. Please save it again or upload it as a PDF.')

        # Last, once the file is known to be a real PDF/DOCX of a sane size:
        # stream it to clamd. No-op unless CLAMAV_ENABLED (see malware_scan).
        from apps.core.services.malware_scan import scan_upload
        scan_upload(file)

        return file


class FileSaveMixin:
    """Mixin to handle file metadata on save."""
    
    def save_with_file_metadata(self, commit=True):
        """Save instance with file_name and file_type populated."""
        instance = super().save(commit=False)
        file = self.cleaned_data.get('file')
        if file:
            instance.file_name = file.name
            _, raw_ext = os.path.splitext(file.name)
            instance.file_type = raw_ext.lstrip('.').lower()
        if commit:
            instance.save()
        return instance


class JobForm(AriaInvalidMixin, forms.ModelForm):
    """Form for creating and editing job descriptions."""

    # Not a model field on the form: Job.assessments is a JSONField holding
    # instrument keys, and a checkbox group is the honest widget for it.
    # Leaving every box clear is a real answer -- that job sends no assessment.
    assessments = forms.MultipleChoiceField(
        required=False,
        choices=sei_instruments.choices,
        widget=forms.CheckboxSelectMultiple,
        label='Assessments',
        help_text='Emailed to a candidate when they are moved to Assessment / Test, '
                  'as one link; the parts open one after another. Leave both clear '
                  'to send none.',
    )

    class Meta:
        model = Job
        fields = [
            'title', 'description', 'status',
            'employment_type', 'location_type', 'location',
            'posted_date', 'closing_date', 'assessment_window_hours',
        ]
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'e.g. Senior Python Developer'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'placeholder': 'Enter job requirements, responsibilities, and qualifications...',
                'rows': 8
            }),
            'status': forms.Select(attrs={'class': 'form-input'}),
            'employment_type': forms.Select(attrs={'class': 'form-input'}),
            'location_type': forms.Select(attrs={'class': 'form-input'}),
            'location': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'e.g. Dhaka, Bangladesh'
            }),
            'posted_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'closing_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
        }
        labels = {
            'title': 'Job Title',
            'description': 'Job Description',
            'status': 'Status',
            'employment_type': 'Employment Type',
            'location_type': 'Location Type',
            'location': 'Location',
            'posted_date': 'Posted Date',
            'closing_date': 'Application Deadline',
            'assessment_window_hours': 'Time to complete',
        }
        help_texts = {
            'assessment_window_hours': 'Counted from the moment the link is sent. After that the link '
                                       'closes; a part already started keeps its own timer.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Title and description are mandatory — a job posting is meaningless
        # without both. (The model leaves description blank=True for flexibility,
        # so we enforce it at the form level.)
        self.fields['title'].required = True
        self.fields['title'].error_messages['required'] = 'Please enter a job title.'
        self.fields['description'].required = True
        self.fields['description'].error_messages['required'] = 'Please enter a job description.'
        self.fields['posted_date'].required = False
        self.fields['closing_date'].required = False
        self.fields['employment_type'].required = False
        self.fields['location_type'].required = False
        self.fields['location'].required = False
        self.fields['employment_type'].choices = [('', 'Select employment type…')] + list(Job.EMPLOYMENT_TYPE_CHOICES)
        self.fields['location_type'].choices = [('', 'Select location type…')] + list(Job.LOCATION_TYPE_CHOICES)
        if self.instance and self.instance.pk:
            self.fields['assessments'].initial = sei_instruments.clean_keys(
                self.instance.assessments)
        self.fields['assessment_window_hours'].required = False

    def is_valid(self):
        valid = super().is_valid()
        # The template shows these two errors under their fields.
        for name in ('title', 'description'):
            if self.errors.get(name):
                self.fields[name].widget.attrs['aria-describedby'] = f'id_{name}_error'
        return valid

    @property
    def assessment_options(self):
        """(checkbox, instrument) pairs, so the template can show each one's
        blurb without a dictionary lookup filter."""
        specs = {i.key: i for i in sei_instruments.all_instruments()}
        return [(choice, specs[choice.data['value']])
                for choice in self['assessments']]

    def clean_assessments(self):
        """Store them in the registry's order, so two jobs with the same set
        email their candidates in the same sequence."""
        return sei_instruments.clean_keys(self.cleaned_data.get('assessments'))

    def clean_assessment_window_hours(self):
        """Left out of a post, the job keeps the window it had."""
        return self.cleaned_data.get('assessment_window_hours') or self.instance.assessment_window_hours

    def clean(self):
        data = super().clean()
        posted = data.get('posted_date')
        closing = data.get('closing_date')
        if posted and closing and closing < posted:
            self.add_error('closing_date', 'Application deadline cannot be before the posted date.')
        return data

    def save(self, commit=True):
        job = super().save(commit=False)
        job.assessments = self.cleaned_data.get('assessments', [])
        if commit:
            job.save()
        return job

    def clean_title(self):
        return clean_label_text(self.cleaned_data.get('title'), required=True)

    def clean_location(self):
        return clean_label_text(self.cleaned_data.get('location'))


class ResumeForm(AriaInvalidMixin, FileValidationMixin, FileSaveMixin, forms.ModelForm):
    """Form for creating and editing resumes - only name and file required, AI handles the rest."""

    class Meta:
        model = Resume
        fields = ['candidate_name', 'email', 'phone', 'file', 'source', 'source_detail']
        widgets = {
            'candidate_name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'Enter candidate full name',
                'autocomplete': 'name',
            }),
            'email': forms.EmailInput(attrs={
                'class': 'form-input',
                'placeholder': 'candidate@example.com',
                'autocomplete': 'email',
                'inputmode': 'email',
            }),
            'phone': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': '+880 1XXX-XXXXXX',
                'type': 'tel',
                'autocomplete': 'tel',
                'inputmode': 'tel',
            }),
            'file': forms.FileInput(attrs={
                'class': 'form-input-file',
                'accept': '.pdf,.docx'
            }),
            'source': forms.Select(attrs={'class': 'form-input'}),
            'source_detail': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'Referrer name or employee ID, event, etc.',
            }),
        }
        labels = {
            'candidate_name': 'Candidate Name',
            'email': 'Email Address',
            'phone': 'Phone Number',
            'file': 'Resume File',
            'source': 'Source',
            'source_detail': 'Source details',
        }

    def __init__(self, *args, require_contact=False, require_readable=False, with_source=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_readable = require_readable
        if with_source:
            self.fields['source'].choices = sources.RECRUITER_CHOICES
            self.fields['source'].required = False
            self.fields['source'].initial = sources.RECRUITER
            self.fields['source_detail'].required = False
        else:
            del self.fields['source']
            del self.fields['source_detail']
        self.fields['email'].required = False
        self.fields['phone'].required = False
        # The model field is blank=True for flexibility, but a submitted
        # application/resume must actually include a file.
        self.fields['file'].required = True
        # On the public careers form every field is required so recruiters get
        # complete, contactable applications.
        if require_contact:
            self.fields['email'].required = True
            self.fields['phone'].required = True

    UNREADABLE_MESSAGE = (
        'We could not read any text in this file. It looks like a scanned image or a picture '
        'of your CV. Please upload it as a text-based PDF (for example "Save as PDF" from Word '
        'or Google Docs, or "PDF Standard" from Canva) or as a Word (.docx) file.'
    )

    def clean_file(self):
        """Validate uploaded file using mixin; on the public form, insist on readable text."""
        upload = self.validate_resume_file(self.cleaned_data.get('file'))
        if upload and self.require_readable:
            from apps.core.services.document_extractor import DocumentExtractor
            extension = os.path.splitext(upload.name)[1].lstrip('.').lower()
            if not DocumentExtractor.has_text_layer(upload, extension):
                raise forms.ValidationError(self.UNREADABLE_MESSAGE)
        return upload

    def clean_candidate_name(self):
        return clean_applicant_name(self.cleaned_data.get('candidate_name'), required=True)

    def clean(self):
        data = super().clean()
        if 'source' in self.fields:
            data['source'], data['source_detail'] = sources.for_recruiter(
                data.get('source'), data.get('source_detail'))
        if self.fields['email'].required and not (data.get('email') or '').strip():
            self.add_error('email', 'This field is required.')
        phone_required = self.fields['phone'].required
        try:
            data['phone'] = clean_phone_text(data.get('phone'), required=phone_required)
        except forms.ValidationError as exc:
            self.add_error('phone', exc)
        return data

    def save(self, commit=True):
        """Save with file metadata using mixin."""
        return self.save_with_file_metadata(commit)


class ResumeEditForm(AriaInvalidMixin, FileValidationMixin, FileSaveMixin, forms.ModelForm):
    """Form for editing resumes - includes AI-generated fields that can be manually adjusted."""

    class Meta:
        model = Resume
        fields = ['candidate_name', 'email', 'phone', 'file',
                  'experience_score', 'education_score', 'skills_score',
                  'certification_score', 'achievement_score', 'final_score']
        widgets = {
            'candidate_name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'Enter candidate full name'
            }),
            'email': forms.EmailInput(attrs={
                'class': 'form-input',
                'placeholder': 'candidate@example.com'
            }),
            'phone': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': '+880 1XXX-XXXXXX'
            }),
            'file': forms.FileInput(attrs={
                'class': 'form-input-file',
                'accept': '.pdf,.docx'
            }),
            'experience_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
            'education_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
            'skills_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
            'certification_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
            'achievement_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
            'final_score': forms.NumberInput(attrs={
                'class': 'form-input',
                'step': '0.1', 'min': '0', 'max': '100',
                'placeholder': '0-100'
            }),
        }
        labels = {
            'candidate_name': 'Candidate Name',
            'email': 'Email Address',
            'phone': 'Phone Number',
            'file': 'Resume File',
            'experience_score': 'Experience Score',
            'education_score': 'Education Score',
            'skills_score': 'Skills Score',
            'certification_score': 'Certification Score',
            'achievement_score': 'Achievement Score',
            'final_score': 'Final Score',
        }
    
    SCORE_FIELDS = ('experience_score', 'education_score', 'skills_score',
                    'certification_score', 'achievement_score', 'final_score')

    # The scores as they stood when the page was drawn. Screening can finish
    # while the page is open, and the empty boxes it was drawn with must not
    # then be saved over the fresh scores.
    scores_seen = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['scores_seen'].initial = self.score_signature(self.instance)

    @classmethod
    def score_signature(cls, resume):
        return '|'.join([resume.screening_status or ''] +
                        ['' if getattr(resume, f) is None else f'{float(getattr(resume, f)):g}'
                         for f in cls.SCORE_FIELDS])

    def clean_file(self):
        """Validate a newly uploaded file; the one already stored was checked on upload."""
        if 'file' not in self.files:
            return self.cleaned_data.get('file')
        return self.validate_resume_file(self.cleaned_data.get('file'))

    def clean_candidate_name(self):
        return clean_person_text(self.cleaned_data.get('candidate_name'), required=True)

    def clean_phone(self):
        return clean_phone_text(self.cleaned_data.get('phone'))

    def save(self, commit=True):
        """Save with file metadata using mixin."""
        if 'file' not in self.changed_data:
            return super(FileSaveMixin, self).save(commit)
        return self.save_with_file_metadata(commit)


class UserEditForm(AriaInvalidMixin, forms.ModelForm):
    """A staff account's name, sign-in name, email and access."""

    class Meta:
        from django.contrib.auth import get_user_model
        model = get_user_model()
        fields = ['first_name', 'last_name', 'username', 'email', 'is_staff', 'is_superuser']

    def clean_first_name(self):
        return clean_person_text(self.cleaned_data.get('first_name'))

    def clean_last_name(self):
        return clean_person_text(self.cleaned_data.get('last_name'))

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip()
        if email and type(self.instance).objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('Another account already uses this email address.')
        return email

