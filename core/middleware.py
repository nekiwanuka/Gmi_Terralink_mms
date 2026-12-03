from django.http import HttpResponseForbidden


class SuperuserAdminOnlyMiddleware:
    """Keep Django's admin separate from business-system roles and staff flags."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (request.path_info.startswith("/admin/")
                and request.user.is_authenticated
                and not request.user.is_superuser):
            return HttpResponseForbidden("The admin panel is for Admin users only.")
        return self.get_response(request)
