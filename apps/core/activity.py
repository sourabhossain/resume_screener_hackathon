import logging

logger = logging.getLogger(__name__)


def log_activity(action_type, description, *, actor=None, resume=None, job=None, metadata=None):
    from .models import Activity
    if resume and not job:
        job = resume.job
    try:
        return Activity.objects.create(
            actor=actor, resume=resume, job=job,
            action_type=action_type, description=description,
            metadata=metadata or {},
        )
    except Exception:
        logger.exception('activity.log_failed type=%s', action_type)
        return None
