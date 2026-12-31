import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase, Client

from .models import Role, UserRole
from .permissions import has_perm, has_any_perm, has_module_access
from .registry import DEFAULT_ROLES, all_codenames

User = get_user_model()


@pytest.fixture
def viewer_role(db):
    return Role.objects.create(
        name='Test Viewer',
        permissions=['dashboard.view', 'jobs.view', 'candidates.view'],
    )


@pytest.fixture
def admin_role(db):
    return Role.objects.create(
        name='Test Admin',
        permissions=all_codenames(),
    )


@pytest.fixture
def user_with_role(db, viewer_role):
    user = User.objects.create_user('viewer', password='pass')
    UserRole.objects.create(user=user, role=viewer_role)
    return user


@pytest.fixture
def user_without_role(db):
    return User.objects.create_user('norole', password='pass')


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser('admin', password='pass')


def test_superuser_has_all_perms(superuser):
    assert has_perm(superuser, 'jobs.view')
    assert has_perm(superuser, 'users.delete')
    assert has_perm(superuser, 'roles.edit')


def test_user_with_role_limited(user_with_role):
    assert has_perm(user_with_role, 'jobs.view')
    assert has_perm(user_with_role, 'dashboard.view')
    assert not has_perm(user_with_role, 'jobs.add')
    assert not has_perm(user_with_role, 'users.view')


def test_user_without_role_gets_all_perms_except_admin(user_without_role):
    assert has_perm(user_without_role, 'jobs.view')
    assert has_perm(user_without_role, 'dashboard.view')
    assert not has_perm(user_without_role, 'users.view')
    assert not has_perm(user_without_role, 'roles.view')


def test_has_any_perm(user_with_role):
    assert has_any_perm(user_with_role, 'jobs.add', 'jobs.view')
    assert not has_any_perm(user_with_role, 'users.view', 'users.add')


def test_has_module_access(user_with_role):
    assert has_module_access(user_with_role, 'jobs')
    assert not has_module_access(user_with_role, 'users')


def test_role_user_count(viewer_role, user_with_role):
    assert viewer_role.user_count == 1


def test_role_has_perm(viewer_role):
    assert viewer_role.has_perm('jobs.view')
    assert not viewer_role.has_perm('jobs.delete')


def test_perm_required_redirects_unauthorized(client, db, viewer_role):
    user = User.objects.create_user('limited', password='pass')
    UserRole.objects.create(user=user, role=viewer_role)
    client.login(username='limited', password='pass')
    resp = client.get('/users/')
    assert resp.status_code == 302


def test_perm_required_allows_authorized(client, db, admin_role):
    user = User.objects.create_user('admin_user', password='pass')
    UserRole.objects.create(user=user, role=admin_role)
    client.login(username='admin_user', password='pass')
    resp = client.get('/users/')
    assert resp.status_code == 200


class TestRoleViews(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('admin', password='pass')
        self.client = Client()
        self.client.login(username='admin', password='pass')

    def test_role_list(self):
        resp = self.client.get('/roles/')
        self.assertEqual(resp.status_code, 200)

    def test_role_create(self):
        resp = self.client.post('/roles/create/', {
            'name': 'Custom Role',
            'description': 'Test',
            'perm_jobs.view': 'on',
            'perm_jobs.add': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        role = Role.objects.get(name='Custom Role')
        self.assertIn('jobs.view', role.permissions)
        self.assertIn('jobs.add', role.permissions)
        self.assertNotIn('users.view', role.permissions)

    def test_role_edit(self):
        role = Role.objects.create(name='Editable', permissions=['jobs.view'])
        resp = self.client.post(f'/roles/{role.pk}/edit/', {
            'name': 'Editable Updated',
            'description': 'Changed',
            'perm_jobs.view': 'on',
            'perm_jobs.edit': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        role.refresh_from_db()
        self.assertEqual(role.name, 'Editable Updated')
        self.assertIn('jobs.edit', role.permissions)

    def test_system_role_cannot_be_deleted(self):
        role = Role.objects.create(name='System', is_system=True)
        resp = self.client.post(f'/roles/{role.pk}/delete/')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Role.objects.filter(pk=role.pk).exists())

    def test_role_with_users_cannot_be_deleted(self):
        role = Role.objects.create(name='InUse')
        user = User.objects.create_user('assigned', password='pass')
        UserRole.objects.create(user=user, role=role)
        resp = self.client.post(f'/roles/{role.pk}/delete/')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Role.objects.filter(pk=role.pk).exists())

    def test_user_role_assign(self):
        role = Role.objects.create(name='Assignable', permissions=['jobs.view'])
        user = User.objects.create_user('target', password='pass')
        resp = self.client.post(f'/user-roles/{user.pk}/assign/', {'role': role.pk})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(user.rbac.role, role)

    def test_user_role_remove(self):
        role = Role.objects.create(name='Removable', permissions=['jobs.view'])
        user = User.objects.create_user('target2', password='pass')
        UserRole.objects.create(user=user, role=role)
        resp = self.client.post(f'/user-roles/{user.pk}/assign/', {'role': ''})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(UserRole.objects.filter(user=user).exists())


def test_default_roles_seeded(db):
    for name in DEFAULT_ROLES:
        assert Role.objects.filter(name=name).exists(), f'Missing default role: {name}'


def test_seed_migration_assigned_superusers(db):
    su = User.objects.filter(is_superuser=True).first()
    if su:
        assert UserRole.objects.filter(user=su).exists()
