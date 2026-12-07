from django.conf import settings
from django.utils.translation import get_language

from .access import get_user_primary_role, user_effective_roles
from .models import BusinessProfile
from .site_access import has_all_site_access


def gmi_context(request):
    """Inject business profile and current user role into every template."""
    profile = BusinessProfile.objects.filter(id=1).first()
    currency_code = profile.currency_code if profile else BusinessProfile.CURRENCY_UGX
    sidebar_ink = "#cfc9b8"
    if profile:
        channels = [int(profile.sidebar_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        luminance = sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
        sidebar_ink = "#15171a" if luminance >= 0.42 else "#f2f5f8"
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
        "sidebar_ink": sidebar_ink,
        "user_role": user_role,
        "user_roles": user_roles,
        "all_site_access": has_all_site_access(request.user),
        "currency_code": currency_code,
        "currency_choices": BusinessProfile.CURRENCY_CHOICES,
        "current_language": get_language(),
        "language_choices": settings.LANGUAGES,
    }
