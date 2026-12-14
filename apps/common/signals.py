import logging
from functools import wraps

from django.db import transaction

logger = logging.getLogger(__name__)


def safe_handler(fn):
    """Wrap a signal receiver: a failure is logged and rolled back to a savepoint instead of breaking the caller.

    Use for best-effort reactions (notifications, SLA tracking) so a bug there can never undo a business action.
    """
    @wraps(fn)
    def wrapper(sender, **kwargs):
        try:
            with transaction.atomic():
                fn(sender, **kwargs)
        except Exception:  # noqa: BLE001
            logger.exception("Signal handler %s failed", fn.__name__)
    return wrapper
