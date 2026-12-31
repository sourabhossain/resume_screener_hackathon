from django import template

from apps.rbac.permissions import has_perm as _has_perm, has_module_access as _has_module

register = template.Library()


@register.simple_tag(takes_context=True)
def has_perm(context, *codenames):
    request = context.get('request')
    if not request or not hasattr(request, 'user'):
        return False
    return _has_perm(request.user, *codenames)


@register.simple_tag(takes_context=True)
def has_module(context, module):
    request = context.get('request')
    if not request or not hasattr(request, 'user'):
        return False
    return _has_module(request.user, module)
