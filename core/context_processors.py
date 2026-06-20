from django.conf import settings
from django.utils.translation import get_language

from .access import get_user_primary_role, user_effective_roles
from .models import BusinessProfile


def gmi_context(request):
    """Inject business profile and current user role into every template."""
    profile = BusinessProfile.objects.filter(id=1).first()
    currency_code = profile.currency_code if profile else BusinessProfile.CURRENCY_UGX
    profile_logo_url = None
    if profile and profile.logo:
        try:
            if profile.logo.storage.exists(profile.logo.name):
                profile_logo_url = profile.logo.url
        except Exception:
            profile_logo_url = None
    user_role = None
    user_roles = []
    if request.user.is_authenticated:
        user_role = get_user_primary_role(request.user)
        user_roles = sorted(user_effective_roles(request.user))
    return {
        "profile": profile,
        "profile_logo_url": profile_logo_url,
        "user_role": user_role,
        "user_roles": user_roles,
        "currency_code": currency_code,
        "currency_choices": BusinessProfile.CURRENCY_CHOICES,
        "current_language": get_language(),
        "language_choices": settings.LANGUAGES,
    }
