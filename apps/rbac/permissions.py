from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect


def _user_perms(user):
    if not user.is_authenticated:
        return set()
    from .registry import all_codenames
    if user.is_superuser:
        return set(all_codenames())
    try:
        return set(user.rbac.role.permissions)
    except Exception:
        _staff_only = ('users.', 'roles.', 'hr_verification.', 'reference_checks.', 'assessments.')
        if user.is_staff:
            return {c for c in all_codenames() if not c.startswith(('users.', 'roles.'))}
        return {c for c in all_codenames() if not c.startswith(_staff_only)}


def has_perm(user, *codenames):
    perms = _user_perms(user)
    return all(c in perms for c in codenames)


def has_any_perm(user, *codenames):
    perms = _user_perms(user)
    return any(c in perms for c in codenames)


def has_module_access(user, module):
    perms = _user_perms(user)
    return any(c.startswith(f'{module}.') for c in perms)


def perm_required(*codenames):
    def decorator(view_fn):
        @login_required
        @wraps(view_fn)
        def wrapped(request, *args, **kwargs):
            if has_perm(request.user, *codenames):
                return view_fn(request, *args, **kwargs)
            messages.error(request, "You don't have permission to access this page.")
            return redirect('core:dashboard')
        return wrapped
    return decorator


class PermContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if hasattr(request, 'user') and request.user.is_authenticated:
            request.user_perms = _user_perms(request.user)
            try:
                request.user_role = request.user.rbac.role
            except Exception:
                request.user_role = None
        else:
            request.user_perms = set()
            request.user_role = None
        return self.get_response(request)
