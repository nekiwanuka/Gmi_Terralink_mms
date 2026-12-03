from django.contrib.auth.models import Group

from .models import UserProfile

FULL_ACCESS_ROLES = {
    UserProfile.ROLE_OWNER, UserProfile.ROLE_ADMIN,
    UserProfile.ROLE_GENERAL_MANAGER,
}
LEGACY_ROLE_INHERITANCE = {
    UserProfile.ROLE_WAREHOUSE_MANAGER: {UserProfile.ROLE_WAREHOUSE},
    UserProfile.ROLE_SALES_ATTENDANT: {UserProfile.ROLE_SALES},
    UserProfile.ROLE_STORE_MANAGER: {
        UserProfile.ROLE_OPERATIONS,
        UserProfile.ROLE_SALES,
    },
}


def role_values():
    return [value for value, _label in UserProfile.ROLE_CHOICES]


def role_value_set():
    return set(role_values())


def get_user_primary_role(user):
    if not getattr(user, "is_authenticated", False):
        return None
    try:
        return user.profile.role
    except (AttributeError, UserProfile.DoesNotExist):
        return UserProfile.ROLE_OWNER if user.is_superuser else None


def ensure_role_permission_groups():
    groups = []
    for role_name in role_values():
        group, _created = Group.objects.get_or_create(name=role_name)
        groups.append(group)
    return groups


def get_selected_role_permissions(user):
    if not getattr(user, "is_authenticated", False):
        return set()
    return set(
        user.groups.filter(name__in=role_values()).values_list("name", flat=True)
    )


def normalize_role_permissions(selected_roles, primary_role=None):
    allowed_roles = role_value_set()
    normalized = {role for role in selected_roles if role in allowed_roles}
    if primary_role in allowed_roles:
        normalized.add(primary_role)
    return normalized


def set_user_role_permissions(user, selected_roles, primary_role=None):
    role_groups = ensure_role_permission_groups()
    role_groups_by_name = {group.name: group for group in role_groups}
    normalized = normalize_role_permissions(selected_roles, primary_role)

    user.groups.remove(*role_groups)
    if normalized:
        user.groups.add(*(role_groups_by_name[role] for role in normalized))
    return normalized


def _expand_full_access_roles(roles):
    roles = set(roles)
    if roles.intersection(FULL_ACCESS_ROLES):
        return role_value_set()
    return roles


def _legacy_effective_roles(primary_role):
    roles = {primary_role} if primary_role else set()
    roles = _expand_full_access_roles(roles)
    roles.update(LEGACY_ROLE_INHERITANCE.get(primary_role, set()))
    return roles


def user_effective_roles(user):
    if not getattr(user, "is_authenticated", False):
        return set()
    if user.is_superuser:
        return role_value_set()

    primary_role = get_user_primary_role(user)
    selected_permissions = get_selected_role_permissions(user)
    if selected_permissions:
        return _expand_full_access_roles(
            normalize_role_permissions(selected_permissions, primary_role)
        )
    return _legacy_effective_roles(primary_role)
