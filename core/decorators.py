from functools import wraps

from django.shortcuts import redirect

from .access import user_effective_roles


def role_required(*allowed_roles):
    """Restrict a view to users with one of the requested app roles.

    Superusers always pass.  Unauthenticated users are sent to login.
    Users with an incompatible role see the access-denied page.
    """

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect(f"/login/?next={request.path}")
            if request.user.is_superuser:
                return view_func(request, *args, **kwargs)
            effective_roles = user_effective_roles(request.user)
            if not effective_roles.intersection(set(allowed_roles)):
                return redirect("access_denied")
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator
