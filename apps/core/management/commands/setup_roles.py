from django.core.management.base import BaseCommand
from django.contrib.auth.models import Group


ROLES = ['Admin', 'Recruiter', 'Hiring Manager', 'Viewer']


class Command(BaseCommand):
    help = 'Create default RBAC groups'

    def handle(self, *args, **options):
        for name in ROLES:
            _, created = Group.objects.get_or_create(name=name)
            status = 'created' if created else 'exists'
            self.stdout.write(f'  {name}: {status}')
        self.stdout.write(self.style.SUCCESS('Done.'))
