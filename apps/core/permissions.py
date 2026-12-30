from functools import wraps

from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden

ROLES = {
    'admin': 'Admin',
    'recruiter': 'Recruiter',
    'hiring_manager': 'Hiring Manager',
    'viewer': 'Viewer',
}

ROLE_HIERARCHY = ['admin', 'recruiter', 'hiring_manager', 'viewer']


def _user_roles(user):
    return set(
        user.groups.values_list('name', flat=True)
    )


def has_role(user, *roles):
    if user.is_superuser:
        return True
    return bool(_user_roles(user) & set(roles))


def role_required(*roles):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapper(request, *args, **kwargs):
            if has_role(request.user, *roles):
                return view_func(request, *args, **kwargs)
            return HttpResponseForbidden(
                '<h1>403 Forbidden</h1><p>You do not have permission to access this page.</p>'
            )
        return wrapper
    return decorator


def staff_or_role(*roles):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapper(request, *args, **kwargs):
            if request.user.is_staff or has_role(request.user, *roles):
                return view_func(request, *args, **kwargs)
            return HttpResponseForbidden(
                '<h1>403 Forbidden</h1><p>You do not have permission to access this page.</p>'
            )
        return wrapper
    return decorator
