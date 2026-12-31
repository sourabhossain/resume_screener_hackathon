from collections import OrderedDict

ACTION_LABELS = OrderedDict([
    ('view', 'View'),
    ('add', 'Add'),
    ('edit', 'Edit'),
    ('delete', 'Delete'),
    ('export', 'Export'),
])

MODULES = OrderedDict([
    ('dashboard', {
        'label': 'Dashboard',
        'actions': ['view'],
        'sidebar': 'core:dashboard',
    }),
    ('jobs', {
        'label': 'Jobs',
        'actions': ['view', 'add', 'edit', 'delete'],
        'sidebar': 'core:job_list',
    }),
    ('candidates', {
        'label': 'Candidates',
        'actions': ['view', 'add', 'edit', 'delete', 'export'],
    }),
    ('activity', {
        'label': 'Activity Feed',
        'actions': ['view'],
        'sidebar': 'core:activity_feed',
    }),
    ('analytics', {
        'label': 'Analytics',
        'actions': ['view'],
        'sidebar': 'core:analytics',
    }),
    ('templates', {
        'label': 'Email Templates',
        'actions': ['view', 'add', 'edit', 'delete'],
        'sidebar': 'core:email_template_list',
    }),
    ('workflows', {
        'label': 'Workflows',
        'actions': ['view', 'add', 'edit', 'delete'],
        'sidebar': 'core:workflow_rule_list',
    }),
    ('interviews', {
        'label': 'Interviews',
        'actions': ['view', 'add', 'edit', 'delete'],
    }),
    ('offer_letters', {
        'label': 'Offer Letters',
        'actions': ['view', 'add', 'edit', 'delete'],
    }),
    ('assessments', {
        'label': 'Assessments',
        'actions': ['view', 'add', 'edit'],
    }),
    ('employee_forms', {
        'label': 'Employee Forms',
        'actions': ['view', 'add', 'edit'],
    }),
    ('hr_verification', {
        'label': 'HR Verification',
        'actions': ['view', 'add', 'edit'],
    }),
    ('reference_checks', {
        'label': 'Reference Checks',
        'actions': ['view', 'add', 'edit'],
    }),
    ('talent_pool', {
        'label': 'Talent Pool',
        'actions': ['view'],
        'sidebar': 'core:talent_pool',
    }),
    ('users', {
        'label': 'User Management',
        'actions': ['view', 'add', 'edit', 'delete'],
        'sidebar': 'core:user_list',
    }),
    ('roles', {
        'label': 'Roles & Permissions',
        'actions': ['view', 'add', 'edit', 'delete'],
        'sidebar': 'rbac:role_list',
    }),
])


def all_codenames():
    out = []
    for mod_key, mod in MODULES.items():
        for action in mod['actions']:
            out.append(f'{mod_key}.{action}')
    return out


def all_codenames_grouped():
    out = []
    for mod_key, mod in MODULES.items():
        actions = []
        for action in mod['actions']:
            actions.append({
                'codename': f'{mod_key}.{action}',
                'action': action,
                'label': ACTION_LABELS.get(action, action.title()),
            })
        out.append({
            'module': mod_key,
            'label': mod['label'],
            'actions': actions,
        })
    return out


DEFAULT_ROLES = {
    'Super Admin': {
        'description': 'Full access to everything. Cannot be deleted.',
        'permissions': all_codenames(),
        'is_system': True,
    },
    'Admin': {
        'description': 'Full access except role and user management.',
        'permissions': [
            c for c in all_codenames()
            if not c.startswith('users.') and not c.startswith('roles.')
        ],
        'is_system': True,
    },
    'Recruiter': {
        'description': 'Manage jobs, candidates, interviews, and assessments.',
        'permissions': [
            'dashboard.view',
            'jobs.view', 'jobs.add', 'jobs.edit',
            'candidates.view', 'candidates.add', 'candidates.edit', 'candidates.export',
            'activity.view',
            'analytics.view',
            'interviews.view', 'interviews.add', 'interviews.edit',
            'offer_letters.view',
            'assessments.view', 'assessments.add', 'assessments.edit',
            'employee_forms.view',
            'hr_verification.view',
            'reference_checks.view',
            'talent_pool.view',
        ],
        'is_system': True,
    },
    'Viewer': {
        'description': 'Read-only access to jobs and candidates.',
        'permissions': [
            'dashboard.view',
            'jobs.view',
            'candidates.view',
            'activity.view',
            'analytics.view',
            'talent_pool.view',
        ],
        'is_system': True,
    },
}
