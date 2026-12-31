from django.contrib import messages
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404, redirect, render

from .forms import RoleForm
from .models import Role, UserRole
from .permissions import perm_required
from .registry import ACTION_LABELS, all_codenames_grouped

User = get_user_model()


def _permission_matrix():
    rows = []
    all_actions = list(ACTION_LABELS.keys())
    for group in all_codenames_grouped():
        action_set = {a['action'] for a in group['actions']}
        cells = []
        for action in all_actions:
            if action in action_set:
                cells.append({
                    'codename': f"{group['module']}.{action}",
                    'applicable': True,
                })
            else:
                cells.append({'codename': '', 'applicable': False})
        rows.append({
            'module': group['module'],
            'label': group['label'],
            'cells': cells,
        })
    return rows


@perm_required('roles.view')
def role_list(request):
    roles = Role.objects.all()
    return render(request, 'rbac/role_list.html', {'roles': roles})


@perm_required('roles.add')
def role_create(request):
    if request.method == 'POST':
        form = RoleForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, f'Role "{form.instance.name}" created.')
            return redirect('rbac:role_list')
    else:
        form = RoleForm()
    return render(request, 'rbac/role_form.html', {
        'form': form,
        'modules': _permission_matrix(),
        'action_labels': ACTION_LABELS,
        'selected_perms': set(),
        'editing': False,
    })


@perm_required('roles.edit')
def role_edit(request, pk):
    role = get_object_or_404(Role, pk=pk)
    if request.method == 'POST':
        form = RoleForm(request.POST, instance=role)
        if form.is_valid():
            form.save()
            messages.success(request, f'Role "{role.name}" updated.')
            return redirect('rbac:role_list')
    else:
        form = RoleForm(instance=role)
    return render(request, 'rbac/role_form.html', {
        'form': form,
        'role': role,
        'modules': _permission_matrix(),
        'action_labels': ACTION_LABELS,
        'selected_perms': set(role.permissions),
        'editing': True,
    })


@perm_required('roles.delete')
def role_delete(request, pk):
    role = get_object_or_404(Role, pk=pk)
    if role.is_system:
        messages.error(request, 'System roles cannot be deleted.')
        return redirect('rbac:role_list')
    if role.assignments.exists():
        messages.error(
            request,
            f'Cannot delete "{role.name}" — {role.user_count} user(s) assigned. '
            'Reassign them first.',
        )
        return redirect('rbac:role_list')
    if request.method == 'POST':
        name = role.name
        role.delete()
        messages.success(request, f'Role "{name}" deleted.')
        return redirect('rbac:role_list')
    return render(request, 'rbac/role_delete.html', {'role': role})


@perm_required('users.view')
def user_role_list(request):
    users = User.objects.select_related('rbac__role').order_by(
        '-is_superuser', '-is_active', 'username',
    )
    roles = Role.objects.all()
    return render(request, 'rbac/user_roles.html', {
        'users': users,
        'roles': roles,
    })


@perm_required('users.edit')
def user_role_assign(request, pk):
    user = get_object_or_404(User, pk=pk)
    if request.method == 'POST':
        role_id = request.POST.get('role')
        if role_id:
            role = get_object_or_404(Role, pk=role_id)
            UserRole.objects.update_or_create(
                user=user,
                defaults={'role': role},
            )
            messages.success(
                request,
                f'{user.username} assigned to "{role.name}".',
            )
        else:
            UserRole.objects.filter(user=user).delete()
            messages.success(
                request,
                f'Role removed from {user.username}.',
            )
    return redirect('rbac:user_roles')
