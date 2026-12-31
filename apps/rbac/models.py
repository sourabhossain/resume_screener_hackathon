from django.conf import settings
from django.db import models


class Role(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    permissions = models.JSONField(default=list)
    is_system = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_system', 'name']

    def __str__(self):
        return self.name

    @property
    def user_count(self):
        return self.assignments.count()

    def has_perm(self, codename):
        return codename in self.permissions


class UserRole(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='rbac',
    )
    role = models.ForeignKey(
        Role,
        on_delete=models.PROTECT,
        related_name='assignments',
    )
    assigned_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'User Role Assignment'

    def __str__(self):
        return f'{self.user.username} → {self.role.name}'
