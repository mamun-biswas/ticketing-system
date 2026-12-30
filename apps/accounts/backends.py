"""Authentication backend with sign-in lockout and vendor-status check (Phase 10).

Used for every sign-in form, including the Django admin site.
- Too many failed attempts for a username or from one address -> refused for LOGIN_LOCKOUT_MINUTES
  (a "Sign-in blocked" row is written to the login history instead of another failure).
- Staff of a vendor that is not "active" (suspended, terminated, inactive) cannot sign in, and their open
  sessions end on the next request (Django checks `user_can_authenticate` when it loads the session user).
"""
from django.contrib.auth.backends import ModelBackend

from apps.audit_logs.models import LoginEvent
from apps.audit_logs.services import lockout_state, record_login_event


def vendor_allows_access(user):
    vendor = getattr(user, "vendor", None) if getattr(user, "vendor_id", None) else None
    return vendor is None or vendor.status == "active"


class HardenedModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(self._username_field())
        if username:
            locked, _ = lockout_state(username, request)
            if locked:
                return self._refuse(request, username)
        user = super().authenticate(request, username=username, password=password, **kwargs)
        # Sign-ins run at the same time (audit DB-009): guesses sent together all pass the check above. Checked again
        # after the password, so a right guess does not count once the limit was reached meanwhile.
        if user is not None and lockout_state(username, request)[0]:
            return self._refuse(request, username)
        return user

    @staticmethod
    def _refuse(request, username):
        if request is not None:
            request._tv_login_blocked = True  # tells the "failed sign-in" receiver not to count it again
        record_login_event(event=LoginEvent.BLOCKED, request=request, username=str(username))
        return None

    def user_can_authenticate(self, user):
        return super().user_can_authenticate(user) and vendor_allows_access(user)

    @staticmethod
    def _username_field():
        from django.contrib.auth import get_user_model

        return get_user_model().USERNAME_FIELD
