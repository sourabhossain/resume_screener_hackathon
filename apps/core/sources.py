import re
from urllib.parse import quote, unquote

CAREERS = 'careers'
LINKEDIN = 'linkedin'
BDJOBS = 'bdjobs'
FACEBOOK = 'facebook'
REFERRAL = 'referral'
OTHER = 'other'
RECRUITER = 'recruiter'
TALENT_POOL = 'talent_pool'

CHOICES = [
    (CAREERS, 'Careers page'),
    (LINKEDIN, 'LinkedIn'),
    (BDJOBS, 'Bdjobs'),
    (FACEBOOK, 'Facebook'),
    (REFERRAL, 'Referral'),
    (OTHER, 'Other'),
    (RECRUITER, 'Added by recruiter'),
    (TALENT_POOL, 'Talent pool match'),
]
LABELS = dict(CHOICES)

PUBLIC = {CAREERS, LINKEDIN, BDJOBS, FACEBOOK, REFERRAL, OTHER}
SHAREABLE = [LINKEDIN, BDJOBS, FACEBOOK, REFERRAL]
RECRUITER_CHOICES = [(key, LABELS[key]) for key in (RECRUITER, LINKEDIN, BDJOBS, FACEBOOK, REFERRAL, OTHER)]

ALIASES = {
    'direct': CAREERS, 'site': CAREERS, 'website': CAREERS, 'web': CAREERS,
    'li': LINKEDIN, 'lnkd': LINKEDIN, 'linkedin.com': LINKEDIN,
    'bd': BDJOBS, 'bdjobs.com': BDJOBS,
    'fb': FACEBOOK, 'meta': FACEBOOK, 'facebook.com': FACEBOOK,
    'ref': REFERRAL, 'employee_referral': REFERRAL, 'employee-referral': REFERRAL,
}

COOKIE = 'career_src'
COOKIE_MAX_AGE = 30 * 24 * 60 * 60
DETAIL_MAX = 100


def _key(raw) -> str:
    return re.sub(r'[^a-z0-9._-]', '', str(raw or '').strip().lower())[:50]


def _detail(raw) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[^\w .@-]', '', str(raw or ''))).strip()[:DETAIL_MAX]


def clean_detail(raw) -> str:
    return _detail(raw)


def normalize(raw_src, raw_ref='') -> tuple[str, str]:
    key = _key(raw_src)
    if not key:
        return CAREERS, ''
    source = ALIASES.get(key, key if key in PUBLIC else OTHER)
    if source == OTHER:
        return OTHER, '' if key == OTHER else key
    if source == REFERRAL:
        return REFERRAL, _detail(raw_ref)
    return source, ''


def _from_params(params):
    raw = params.get('src') or params.get('utm_source')
    if not raw or not _key(raw):
        return None
    return normalize(raw, params.get('ref', ''))


def from_query(request):
    return _from_params(request.GET)


def remembered(request):
    raw = request.COOKIES.get(COOKIE, '')
    if '|' not in raw:
        return None
    src, ref = raw.split('|', 1)
    if not _key(unquote(src)):
        return None
    return normalize(unquote(src), unquote(ref))


def remember(response, pair) -> None:
    if not pair:
        return
    from django.conf import settings
    source, detail = pair
    response.set_cookie(
        COOKIE, f'{quote(source)}|{quote(detail)}', max_age=COOKIE_MAX_AGE,
        httponly=True, samesite='Lax', secure=getattr(settings, 'SESSION_COOKIE_SECURE', False))


def for_application(request) -> tuple[str, str]:
    return _from_params(request.POST) or from_query(request) or remembered(request) or (CAREERS, '')


def for_recruiter(raw_src, raw_detail='') -> tuple[str, str]:
    key = _key(raw_src)
    if key not in dict(RECRUITER_CHOICES):
        key = RECRUITER
    return key, _detail(raw_detail) if key in (REFERRAL, OTHER) else ''


def as_params(pair):
    if not pair:
        return None
    source, detail = pair
    if source == OTHER:
        return {'src': detail or OTHER, 'ref': ''}
    return {'src': source, 'ref': detail if source == REFERRAL else ''}


def label(source, detail='') -> str:
    text = LABELS.get(source, 'Unknown')
    return f'{text} · {detail}' if detail else text


def tracked_links(request, job):
    from django.urls import reverse
    base = request.build_absolute_uri(reverse('core:careers_apply', args=[job.slug]))
    return [{'key': key, 'label': LABELS[key], 'url': f'{base}?src={key}'} for key in SHAREABLE]
