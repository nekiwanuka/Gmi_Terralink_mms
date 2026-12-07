"""Geographic access is independent of a user's functional role."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q

from .access import get_selected_role_permissions, get_user_primary_role
from .models import BusinessLocation, Location, Site, UserProfile


def has_all_site_access(user):
    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser or get_user_primary_role(user) in (
        UserProfile.ROLE_OWNER, UserProfile.ROLE_ADMIN,
    ) or {UserProfile.ROLE_OWNER, UserProfile.ROLE_ADMIN}.intersection(
        get_selected_role_permissions(user)
    ):
        return True
    try:
        return user.profile.access_all_sites
    except UserProfile.DoesNotExist:
        return False


def accessible_sites(user):
    sites = Site.objects.all()
    if has_all_site_access(user):
        return sites
    if not getattr(user, "is_authenticated", False):
        return sites.none()
    try:
        profile = user.profile
    except UserProfile.DoesNotExist:
        return sites.none()
    return sites.filter(
        Q(location__in=profile.allowed_locations.all())
        | Q(pk__in=profile.allowed_sites.all())
    ).distinct()


def accessible_locations(user):
    locations = BusinessLocation.objects.all()
    if has_all_site_access(user):
        return locations
    if not getattr(user, "is_authenticated", False):
        return locations.none()
    try:
        directly_allowed = user.profile.allowed_locations.all()
    except UserProfile.DoesNotExist:
        return locations.none()
    return locations.filter(
        Q(pk__in=directly_allowed) | Q(pk__in=accessible_sites(user).values("location_id"))
    ).distinct()


def accessible_stock_places(user):
    return Location.objects.filter(site__in=accessible_sites(user))


def scoped_sales_orders(user, queryset):
    return queryset if has_all_site_access(user) else queryset.filter(front_store__site__in=accessible_sites(user))


def scoped_quotations(user, queryset):
    return queryset if has_all_site_access(user) else queryset.filter(site__in=accessible_sites(user))


def scoped_stock_requests(user, queryset):
    if has_all_site_access(user):
        return queryset
    sites = accessible_sites(user)
    return queryset.filter(source__site__in=sites, destination__site__in=sites)


def scoped_stock_movements(user, queryset):
    if has_all_site_access(user):
        return queryset
    sites = accessible_sites(user)
    return queryset.filter(
        (Q(source__isnull=True) | Q(source__site__in=sites))
        & (Q(destination__isnull=True) | Q(destination__site__in=sites))
    )


def can_manage_place_structure(user):
    return bool(getattr(user, "is_superuser", False) or get_user_primary_role(user) in (
        UserProfile.ROLE_OWNER, UserProfile.ROLE_ADMIN,
    ) or {UserProfile.ROLE_OWNER, UserProfile.ROLE_ADMIN}.intersection(
        get_selected_role_permissions(user)
    ))


def require_company_wide_access(user):
    if not has_all_site_access(user):
        raise PermissionDenied("This company-wide feature does not have site-attributed records yet.")


def require_site_access(user, site_id):
    if not site_id or not accessible_sites(user).filter(pk=site_id).exists():
        raise PermissionDenied("You do not have access to this site.")


def require_stock_place_access(user, place):
    if place is None or not accessible_stock_places(user).filter(pk=place.pk).exists():
        raise PermissionDenied("You do not have access to this stock location.")


def parse_user_site_scope(post_data):
    """Validate assignments before creating or updating a user."""
    mode = post_data.get("access_scope", "all")
    if mode not in ("all", "selected"):
        raise ValidationError("Choose all sites or selected locations and sites.")
    location_ids = post_data.getlist("allowed_locations")
    site_ids = post_data.getlist("allowed_sites")
    if any(not value.isdigit() for value in location_ids + site_ids):
        raise ValidationError("Select valid locations and sites.")
    locations = list(BusinessLocation.objects.filter(pk__in=location_ids))
    sites = list(Site.objects.filter(pk__in=site_ids))
    if len(locations) != len(set(location_ids)) or len(sites) != len(set(site_ids)):
        raise ValidationError("Select valid locations and sites.")
    if mode == "selected" and not locations and not sites:
        raise ValidationError("Assign at least one location or site.")
    return mode, locations, sites


def save_user_site_scope(profile, scope):
    mode, locations, sites = scope
    profile.access_all_sites = mode == "all"
    profile.save(update_fields=["access_all_sites"])
    profile.allowed_locations.set(locations if mode == "selected" else [])
    profile.allowed_sites.set(sites if mode == "selected" else [])
