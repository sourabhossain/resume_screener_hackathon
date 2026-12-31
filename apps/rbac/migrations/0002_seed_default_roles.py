from django.db import migrations


def seed_roles(apps, schema_editor):
    from apps.rbac.registry import DEFAULT_ROLES

    Role = apps.get_model('rbac', 'Role')
    UserRole = apps.get_model('rbac', 'UserRole')
    User = apps.get_model('auth', 'User')

    role_objects = {}
    for name, spec in DEFAULT_ROLES.items():
        role, _ = Role.objects.get_or_create(
            name=name,
            defaults={
                'description': spec['description'],
                'permissions': spec['permissions'],
                'is_system': spec['is_system'],
            },
        )
        role_objects[name] = role

    super_admin = role_objects.get('Super Admin')
    admin_role = role_objects.get('Admin')
    if super_admin:
        for user in User.objects.filter(is_superuser=True):
            UserRole.objects.get_or_create(user=user, defaults={'role': super_admin})
    if admin_role:
        for user in User.objects.filter(is_staff=True, is_superuser=False):
            UserRole.objects.get_or_create(user=user, defaults={'role': admin_role})


def unseed(apps, schema_editor):
    Role = apps.get_model('rbac', 'Role')
    Role.objects.filter(is_system=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('rbac', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed_roles, unseed),
    ]
