from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.dispatch import receiver

from .models import LoginEvent
from .services import record_login_event


@receiver(user_logged_in)
def on_login(sender, request, user, **kwargs):
    record_login_event(event=LoginEvent.LOGIN, request=request, user=user)


@receiver(user_logged_out)
def on_logout(sender, request, user, **kwargs):
    record_login_event(event=LoginEvent.LOGOUT, request=request, user=user)


@receiver(user_login_failed)
def on_login_failed(sender, credentials, request=None, **kwargs):
    if request is not None and getattr(request, "_tv_login_blocked", False):
        return  # already recorded as "Sign-in blocked" by the authentication backend
    username = str((credentials or {}).get(get_user_model().USERNAME_FIELD, ""))[:150]
    user = get_user_model()._default_manager.filter(**{get_user_model().USERNAME_FIELD: username}).first() if username else None
    record_login_event(event=LoginEvent.FAILED, request=request, user=user, username=username)
