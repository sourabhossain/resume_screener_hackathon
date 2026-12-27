"""Django forms built at runtime from `schema.STEPS`.

One class handles every step: the questions for the step are turned into form
fields, so there is no per-step form class to keep in sync with the schema.
"""
import base64
import binascii
import os
import re
from decimal import Decimal

from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.core.form_utils import (
    AriaInvalidMixin,
    clean_person_text,
    clean_phone_text,
)

from apps.core.form_logic import ConditionalFormMixin, is_conditional

from . import schema
from .models import EmployeeForm

# Candidate documents are ID scans and certificates, so images are allowed here
# in addition to the PDF/DOCX the resume upload accepts.
ALLOWED_EXTENSIONS = ['pdf', 'doc', 'docx', 'jpg', 'jpeg', 'png', 'webp']
PDF_IMAGE_EXTENSIONS = ['pdf', 'jpg', 'jpeg', 'png', 'webp']
FORMAT_EXTENSIONS = {'pdf_image': PDF_IMAGE_EXTENSIONS}
MAX_FILE_SIZE = schema.MAX_UPLOAD_MB * 1024 * 1024

# Leading bytes per format. Checked so a renamed executable cannot be stored as
# a "certificate" -- the extension alone is attacker-controlled.
MAGIC_BYTES = {
    'pdf': [b'%PDF'],
    'doc': [b'\xd0\xcf\x11\xe0'],
    'docx': [b'PK\x03\x04'],
    'jpg': [b'\xff\xd8\xff'],
    'jpeg': [b'\xff\xd8\xff'],
    'png': [b'\x89PNG\r\n\x1a\n'],
}

# WEBP needs more than a prefix: "RIFF" alone also matches AVI and WAV, so the
# format tag at offset 8 has to be checked too.
HEADER_BYTES = 12


def _header_matches(ext: str, header: bytes) -> bool:
    if ext == 'webp':
        return header[:4] == b'RIFF' and header[8:12] == b'WEBP'
    expected = MAGIC_BYTES.get(ext)
    if not expected:
        return True
    return any(header.startswith(magic) for magic in expected)

# Questions whose free text is a name or a label, so the shared validators from
# core apply. Everything else (addresses, ID numbers, narrative answers) is left
# as plain text: NID numbers and addresses legitimately contain characters the
# name validator rejects.
PERSON_TEXT_KEYS = frozenset({'candidate_full_name'})

# A signature drawn on the canvas arrives as a base64 PNG data: URL. Only PNG is
# accepted, and a ceiling is applied before decoding -- the string is candidate
# controlled, and a multi-megabyte one would be decoded into memory otherwise.
DRAWN_SIGNATURE_PREFIX = re.compile(r'^data:image/png;base64,')
MAX_DRAWN_SIGNATURE_CHARS = 2 * 1024 * 1024

# Dates that record something that has already happened. A future value is a
# typo, and this data is handed to a background-check agency, so it is rejected
# rather than stored. `earliest_joining_date` is deliberately absent — that one
# is supposed to be in the future.
NOT_FUTURE_DATE_KEYS = frozenset({
    'date_of_birth',
    'masters_completion_date',
    'bachelors_completion_date',
    *(f'employer_{i}_start_date' for i in range(1, schema.EMPLOYER_MAX + 1)),
    *(f'employer_{i}_end_date' for i in range(2, schema.EMPLOYER_MAX + 1)),
})

DATE_RANGE_PAIRS = tuple(
    (f'employer_{i}_start_date', f'employer_{i}_end_date')
    for i in range(1, schema.EMPLOYER_MAX + 1)
)

# Addresses the recruiter will contact about the candidate. They must reach
# someone else: an employer's HR office or a referee, never the candidate.
REFEREE_EMAIL_KEYS = (
    *(f'employer_{i}_hr_email' for i in range(1, schema.EMPLOYER_MAX + 1)),
    'reference_1_email', 'reference_2_email',
)

# Dates that are still to come: joining, and the last day of a notice being
# served. A past value is a typo or a stale answer from an earlier visit.
NOT_PAST_DATE_KEYS = frozenset({'earliest_joining_date', 'last_working_day'})

# The current employer's end date may lie ahead (a notice being served), but
# not by more than this: further out it is a mistyped year.
MAX_DAYS_AHEAD = {'employer_1_end_date': 366}


def _validate_upload(upload, formats=None):
    """Size, extension and magic-byte checks for one uploaded document."""
    if not upload:
        return upload

    if upload.size > MAX_FILE_SIZE:
        raise forms.ValidationError(f'File size must be under {schema.MAX_UPLOAD_MB}MB.')

    _, raw_ext = os.path.splitext(upload.name)
    ext = raw_ext.lstrip('.').lower()
    allowed = FORMAT_EXTENSIONS.get(formats, ALLOWED_EXTENSIONS)
    if ext not in allowed:
        if allowed is PDF_IMAGE_EXTENSIONS:
            raise forms.ValidationError('Invalid file type. Allowed: PDF, JPG, PNG or WEBP.')
        raise forms.ValidationError(
            'Invalid file type. Allowed: PDF, DOC, DOCX, JPG, PNG or WEBP.'
        )

    upload.seek(0)
    header = upload.read(HEADER_BYTES)
    upload.seek(0)
    if not _header_matches(ext, header):
        raise forms.ValidationError(
            f'File content does not match {ext.upper()} format. Please upload a valid file.'
        )

    # Stream to clamd once the file is a real document of a sane size. No-op
    # unless CLAMAV_ENABLED (apps/core/services/malware_scan.py).
    from apps.core.services.malware_scan import scan_upload
    scan_upload(upload)
    return upload


def _decode_drawn_signature(data_url):
    """Turn the canvas's data: URL into an upload the rest of the code can handle.

    The result still goes through `_validate_upload`, so the decoded bytes face
    the same magic-byte check as a file the candidate picked themselves.
    """
    unreadable = forms.ValidationError(
        'Could not read the drawn signature. Please sign again or upload an image.'
    )
    if not DRAWN_SIGNATURE_PREFIX.match(data_url or ''):
        raise unreadable
    encoded = data_url.split(',', 1)[1]
    if len(encoded) > MAX_DRAWN_SIGNATURE_CHARS:
        raise forms.ValidationError('The drawn signature is too large.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise unreadable from exc
    if not raw:
        raise unreadable
    return SimpleUploadedFile('signature.png', raw, content_type='image/png')


class SignatureField(forms.FileField):
    """A signature that may arrive as an upload or as a drawing.

    Never required at this level: a drawn signature posts as text in a companion
    field, so Django would reject it here as a missing file. StepForm.clean
    enforces the requirement once both halves have been looked at.
    """

    def __init__(self, *args, **kwargs):
        kwargs['required'] = False
        super().__init__(*args, **kwargs)


class YesNoBooleanField(forms.BooleanField):
    """A tick box that stores the PDF's 'yes' / 'no' rather than True / False.

    Keeps the stored answer identical to what the old radio produced, so the
    recruiter view, CSV export and any existing submission all still read it the
    same way.
    """

    def clean(self, value):
        return 'yes' if super().clean(value) else 'no'


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """A FileField that cleans a list of uploads instead of a single one."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('widget', MultipleFileInput())
        self.max_files = kwargs.pop('max_files', schema.MAX_FILES_PER_QUESTION)
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        if not data:
            return super().clean(data, initial)
        uploads = data if isinstance(data, (list, tuple)) else [data]
        if len(uploads) > self.max_files:
            raise forms.ValidationError(
                f'Upload at most {self.max_files} files.'
            )
        return [super(MultipleFileField, self).clean(u, initial) for u in uploads]


def _number_field(question, field_class, *, step, inputmode,
                  min_value=None, max_value=None, **extra):
    """A numeric field whose bounds are enforced twice.

    Django re-checks them on POST, and the same min/max/step go onto the input so
    the browser rejects a bad value before the round trip -- which is also what
    stops free text being typed into a field that only ever holds a number.
    """
    low = min_value if min_value is not None else question.get('min_value')
    high = max_value if max_value is not None else question.get('max_value')

    attrs = {'class': 'form-input', 'inputmode': inputmode, 'step': step}
    if low is not None:
        attrs['min'] = low
    if high is not None:
        attrs['max'] = high

    return field_class(
        label=question['label'],
        required=question['required'] and not is_conditional(question),
        help_text=question['help'],
        min_value=low,
        max_value=high,
        widget=forms.NumberInput(attrs=attrs),
        **extra,
    )


def build_field(question):
    """Turn one schema question into a Django form field.

    Text-like widgets carry the shared `form-input` class so these fields look
    like every other form in the app; radio/checkbox lists are styled by the
    template instead, since they render as a list of inputs.
    """
    qtype = question['type']
    common = {
        'label': question['label'],
        'required': question['required'] and not is_conditional(question),
        'help_text': question['help'],
    }
    styled = {'class': 'form-input'}
    if question.get('readonly'):
        styled = {**styled, 'readonly': 'readonly', 'aria-readonly': 'true'}

    if qtype == schema.TEXTAREA:
        return forms.CharField(
            **common, max_length=4000,
            widget=forms.Textarea(attrs={**styled, 'rows': 3}),
        )
    if qtype == schema.EMAIL:
        return forms.EmailField(
            **common, max_length=254, widget=forms.EmailInput(attrs=styled),
        )
    if qtype == schema.PHONE:
        # A phone keypad on mobile, and the browser's saved number on offer.
        return forms.CharField(
            **common, max_length=32,
            widget=forms.TextInput(attrs={**styled, 'type': 'tel', 'inputmode': 'tel', 'autocomplete': 'tel'}),
        )
    if qtype == schema.DATE:
        # The picker itself stops a date on the wrong side of today; the server
        # check in StepForm.clean is the rule.
        limits = {}
        if question['key'] in NOT_PAST_DATE_KEYS:
            limits['min'] = timezone.localdate().isoformat()
        elif question['key'] in NOT_FUTURE_DATE_KEYS:
            limits['max'] = timezone.localdate().isoformat()
        return forms.DateField(
            **common, widget=forms.DateInput(attrs={**styled, 'type': 'date', **limits}),
        )
    if qtype == schema.RADIO:
        return forms.ChoiceField(
            **common, choices=question['choices'], widget=forms.RadioSelect,
        )
    if qtype == schema.SELECT:
        return forms.ChoiceField(
            **common, choices=[('', 'Choose')] + list(question['choices']),
            widget=forms.Select(attrs=styled),
        )
    if qtype == schema.CHECKBOX:
        return forms.MultipleChoiceField(
            **common, choices=question['choices'],
            widget=forms.CheckboxSelectMultiple,
        )
    if qtype == schema.BOOLEAN:
        # required is forced off: a tick box that must be ticked would mean
        # "everyone's addresses are the same", not "answer the question".
        return YesNoBooleanField(
            label=question['label'], required=False, help_text=question['help'],
        )
    if qtype == schema.YEAR:
        # A passing year is always in the past. The ceiling is read per request
        # rather than at import, so it stays right after a New Year without a
        # restart -- the same reasoning as NOT_FUTURE_DATE_KEYS.
        return _number_field(
            question, forms.IntegerField, step='1', inputmode='numeric',
            min_value=schema.EARLIEST_PASSING_YEAR,
            max_value=timezone.localdate().year,
        )
    if qtype == schema.INTEGER:
        return _number_field(
            question, forms.IntegerField, step='1', inputmode='numeric',
        )
    if qtype == schema.DECIMAL:
        decimals = question['decimals']
        return _number_field(
            question, forms.DecimalField, inputmode='decimal',
            step=str(Decimal(1).scaleb(-decimals)) if decimals else '1',
            decimal_places=decimals, max_digits=12,
        )
    if qtype == schema.SIGNATURE:
        return SignatureField(
            label=question['label'], help_text=question['help'],
        )
    if qtype == schema.FILE:
        return forms.FileField(**common)
    if qtype == schema.FILES:
        return MultipleFileField(**common, max_files=question['max_files'])
    return forms.CharField(
        **common, max_length=500, widget=forms.TextInput(attrs=styled),
    )


class StepForm(ConditionalFormMixin, AriaInvalidMixin, forms.Form):
    """The questions of a single step.

    `already_uploaded` lists the file-question keys that already have a stored
    upload, so a required upload does not have to be re-attached when the
    candidate revisits the step via Back.
    """

    def __init__(self, *args, step_key=None, already_uploaded=(), context=None,
                 own_emails=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.logic_context = context or {}
        # The candidate's own addresses, which no referee address may repeat.
        self.own_emails = {e.strip().lower() for e in own_emails if e and e.strip()}
        self.step_key = step_key
        self.step = schema.get_step(step_key)
        self.already_uploaded = set(already_uploaded)
        self.questions = []

        for question in schema.numbered_wizard_questions(step_key, self._branch_answers()):
            field = build_field(question)
            if question['type'] in schema.FILE_TYPES and question['key'] in self.already_uploaded:
                # Already on file -- keep the input available for replacement
                # but stop requiring a new attachment.
                field.required = False
            self.fields[question['key']] = field
            self.questions.append(question)

    def _branch_answers(self) -> dict:
        """Answers that decide which questions this step actually asks.

        Section D renders its role section on the same page, so the field set
        depends on the department. On POST that has to come from `data` -- the
        candidate may have just changed it -- and on GET from what was saved.
        """
        answers = dict(self.initial or {})
        if self.is_bound:
            for key in schema.INLINE_BRANCHES:
                posted = self.data.get(key)
                if posted:
                    answers[key] = posted
        return answers

    def clean(self):
        cleaned = super().clean()
        for question in self.questions:
            key = question['key']
            if key not in cleaned:
                continue
            value = cleaned[key]

            # Before the general file branch: a signature is a file question,
            # but its answer may have arrived as a drawing instead of an upload.
            if question['type'] == schema.SIGNATURE:
                self._clean_signature(cleaned, question)
                continue

            if question['type'] in schema.FILE_TYPES:
                try:
                    formats = question.get('formats')
                    if question['type'] == schema.FILES:
                        cleaned[key] = [_validate_upload(u, formats) for u in (value or [])]
                    elif value:
                        cleaned[key] = _validate_upload(value, formats)
                except forms.ValidationError as exc:
                    self.add_error(key, exc)
                continue

            if question['type'] == schema.PHONE:
                try:
                    cleaned[key] = clean_phone_text(value, required=question['required'])
                except forms.ValidationError as exc:
                    self.add_error(key, exc)
                continue

            if question['type'] == schema.DATE:
                today = timezone.localdate()
                if value and key in NOT_FUTURE_DATE_KEYS and value > today:
                    self.add_error(key, 'This date cannot be in the future.')
                elif value and key in NOT_PAST_DATE_KEYS and value < today:
                    self.add_error(key, 'This date cannot be in the past.')
                elif value and key in MAX_DAYS_AHEAD and (value - today).days > MAX_DAYS_AHEAD[key]:
                    self.add_error(key, 'This date is more than a year ahead. Please check the year.')
                continue

            if question['type'] == schema.TEXT:
                try:
                    if key in PERSON_TEXT_KEYS:
                        cleaned[key] = clean_person_text(value, required=question['required'])
                    else:
                        cleaned[key] = (value or '').strip()
                except forms.ValidationError as exc:
                    self.add_error(key, exc)

        # An employment that ends before it starts is bad data going to a
        # background-check agency, so it is caught here rather than stored.
        for start_key, end_key in DATE_RANGE_PAIRS:
            start = cleaned.get(start_key)
            end = cleaned.get(end_key)
            if start and end and end < start:
                self.add_error(end_key, 'The end date cannot be before the start date.')

        # A referee or employer HR address that is the candidate's own would send
        # the verification to the person being verified.
        own = set(self.own_emails)
        if cleaned.get('personal_email'):
            own.add(str(cleaned['personal_email']).strip().lower())
        for key in REFEREE_EMAIL_KEYS:
            value = (cleaned.get(key) or '').strip().lower()
            if value and value in own and not self.errors.get(key):
                self.add_error(key, 'This is your own email address. Enter the official '
                                    'address of the person or office to contact.')
        # The two references are on separate pages, so the other one is read
        # from what was saved before.
        def reference_email(key):
            value = cleaned.get(key) if key in self.fields else self.logic_context.get(key)
            return (value or '').strip().lower()
        first, second = reference_email('reference_1_email'), reference_email('reference_2_email')
        if first and first == second:
            key = 'reference_2_email' if 'reference_2_email' in self.fields else 'reference_1_email'
            if key in self.fields and not self.errors.get(key):
                self.add_error(key, 'Reference 1 and Reference 2 must be different people.')

        # Nobody can join before they have left their current employer.
        last_day = cleaned.get('last_working_day')
        joining = cleaned.get('earliest_joining_date')
        if last_day and joining and joining < last_day and not self.errors.get('earliest_joining_date'):
            self.add_error('earliest_joining_date',
                           'The joining date cannot be before your last working day.')

        self.apply_logic(cleaned)
        self._mirror_permanent_address(cleaned)
        return cleaned

    def _clean_signature(self, cleaned, question):
        """Resolve an uploaded or drawn signature into one validated upload.

        An upload wins if both are present: the candidate picking a file after
        drawing is them changing their mind, and the canvas keeps its strokes.
        """
        key = question['key']
        upload = cleaned.get(key)

        if not upload:
            drawn = (self.data.get(question['drawn_key']) or '').strip()
            if drawn:
                try:
                    upload = _decode_drawn_signature(drawn)
                except forms.ValidationError as exc:
                    self.add_error(key, exc)
                    return

        if upload:
            try:
                cleaned[key] = _validate_upload(upload, question.get('formats'))
            except forms.ValidationError as exc:
                self.add_error(key, exc)
            return

        cleaned[key] = None
        # `already_uploaded` means a signature is on file from an earlier visit,
        # so returning to this step via Back must not demand it again.
        if (question['required'] and not is_conditional(question)
                and key not in self.already_uploaded):
            self.add_error(
                key, 'Please sign in the box, or upload an image of your signature.'
            )

    def gated_off_file_keys(self):
        """File questions hidden by the answers, for the view to unlink."""
        return self.hidden_file_keys()

    def _mirror_permanent_address(self, cleaned):
        """Q10 "Yes": store the present address as the permanent one too."""
        if 'address_same' not in self.fields:
            return
        if cleaned.get('address_same') == 'yes':
            present = (cleaned.get('present_address') or '').strip()
            if present:
                cleaned['permanent_address'] = present

    def field_groups(self):
        """Bound fields arranged into the step's titled blocks.

        Django templates cannot look a form field up by a loop variable, so the
        pairing happens here rather than via a template filter. Grouped by
        `schema.STEP_GROUPS` so a 23-question step renders as a few short blocks.
        """
        return [
            {
                'title': block['title'],
                'fields': [
                    {
                        'question': question,
                        'field': self[question['key']],
                        'half': schema.is_half_width(question),
                        'label': schema.wizard_label(question),
                    }
                    for question in block['questions']
                ],
            }
            for block in schema.question_groups(self.step_key, self._branch_answers())
        ]

    def storable_answers(self):
        """Cleaned non-file answers, JSON-serialisable for the answers field."""
        out = {}
        for question in self.questions:
            key = question['key']
            if question['type'] in schema.FILE_TYPES or key not in self.cleaned_data:
                continue
            value = self.cleaned_data[key]
            if question['type'] == schema.DATE and value:
                value = value.isoformat()
            elif question['type'] == schema.DECIMAL and value is not None:
                # `answers` is a JSONField and Decimal is not serialisable; float
                # keeps the answer a number for the recruiter view and exports.
                value = float(value)
            out[key] = value
        return out

    def uploads(self):
        """(question_key, [files]) for every file question that got new uploads."""
        out = []
        for question in self.questions:
            key = question['key']
            if question['type'] not in schema.FILE_TYPES:
                continue
            value = self.cleaned_data.get(key)
            if not value:
                continue
            out.append((key, value if isinstance(value, list) else [value]))
        return out


class OtpForm(AriaInvalidMixin, forms.Form):
    """The one-time code emailed alongside the form link."""

    code = forms.CharField(
        label='Verification code',
        # Room for a space or two ("622 992"); ascii_digits strips them.
        max_length=12,
        widget=forms.TextInput(attrs={
            'inputmode': 'numeric',
            'autocomplete': 'one-time-code',
            'placeholder': '0' * EmployeeForm.OTP_DIGITS,
        }),
    )

    def clean_code(self):
        from apps.core.utils import ascii_digits
        code = ascii_digits(self.cleaned_data['code'])
        if not (code.isascii() and code.isdigit()):
            raise forms.ValidationError(
                f'Enter the {EmployeeForm.OTP_DIGITS}-digit code from your email.'
            )
        return code
