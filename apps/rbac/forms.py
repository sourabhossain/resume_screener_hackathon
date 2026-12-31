from django import forms

from .models import Role
from .registry import all_codenames_grouped


class RoleForm(forms.ModelForm):
    class Meta:
        model = Role
        fields = ['name', 'description']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': 'e.g. Senior Recruiter',
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': 'Brief description of this role',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._modules = all_codenames_grouped()

    def save(self, commit=True):
        role = super().save(commit=False)
        selected = []
        for key in self.data:
            if key.startswith('perm_') and self.data[key] == 'on':
                codename = key[5:]
                selected.append(codename)
        role.permissions = sorted(selected)
        if commit:
            role.save()
        return role
