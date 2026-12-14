from .services import unread_count


def unread_notifications(request):
    """Number of unread notifications for the bell in the top bar."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        return {"unread_notifications": unread_count(user)}
    return {}
