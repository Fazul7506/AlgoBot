import logging
from django.conf import settings
from django.core.mail import send_mail
from apps.core.job_queue import shared_task

logger = logging.getLogger(__name__)


def _send_email(subject, message, from_email, recipient_list):
    send_mail(subject, message, from_email, recipient_list, fail_silently=False)


def send_email(subject, message, recipient_list, from_email=None):
    from_email = from_email or settings.DEFAULT_FROM_EMAIL
    try:
        send_email_task.delay(subject, message, from_email, recipient_list)
        return True
    except Exception:
        logger.exception("Failed to persist email delivery job")
        return False


@shared_task(bind=True)
def send_email_task(self, subject, message, from_email, recipient_list):
    try:
        _send_email(subject, message, from_email, recipient_list)
        return True
    except Exception:
        logger.exception("send_email_task failed")
        raise
