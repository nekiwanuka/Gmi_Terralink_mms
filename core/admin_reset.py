"""Four-step, admin-only reset of operational data with durable audit summaries."""

import uuid

from django import forms
from django.apps import apps
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import BusinessProfile, StockLocation, SystemResetAudit


RESET_SESSION_KEY = "admin_system_reset"
RESET_TIMEOUT_SECONDS = 600
MAX_PASSWORD_FAILURES = 3

# Explicit deletion order is required because business records contain PROTECT FKs.
RESET_MODEL_NAMES = (
    "StockRequest", "StockMovement", "Quotation", "SalesOrder",
    "PurchaseOrder", "InventoryItem", "Location", "Site",
    "BusinessLocation", "Category", "Brand", "Client", "ClientCompany", "Supplier",
    "Expense", "PayrollEntry", "MiningEntry", "NoticeTask", "ActionRequest",
)
CASCADE_DELETED = {
    "PurchaseOrderLine", "SalesOrderLine", "QuotationLine", "Invoice",
    "Payment", "Receipt", "StockLocation",
}
PRESERVED = {"BusinessProfile", "UserProfile", "SystemResetAudit"}


class ResetPasswordForm(forms.Form):
    password = forms.CharField(
        label="Current admin password",
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "autofocus": True}),
    )


class ResetConfirmationForm(forms.Form):
    confirmation = forms.CharField(label="Type RESET to permanently delete business data")

    def clean_confirmation(self):
        value = self.cleaned_data["confirmation"].strip().upper()
        if value != "RESET":
            raise forms.ValidationError("Type RESET to confirm.")
        return value


def _check_reset_model_inventory():
    registered = {model.__name__ for model in apps.get_app_config("core").get_models()}
    if registered != set(RESET_MODEL_NAMES) | CASCADE_DELETED | PRESERVED:
        raise RuntimeError("Reset model list is out of date; review new core models before resetting.")


def reset_summary():
    """Aggregate snapshot; deliberately excludes customer names and individual rows."""
    _check_reset_model_inventory()
    return {
        "business_name": BusinessProfile.objects.order_by("pk").values_list("business_name", flat=True).first() or "",
        "records": {
            model.__name__: model.objects.count()
            for model in apps.get_app_config("core").get_models()
            if model.__name__ not in PRESERVED
        },
        "non_admin_users": get_user_model().objects.filter(is_superuser=False).count(),
        "stock_units": StockLocation.objects.aggregate(total=Sum("quantity"))["total"] or 0,
    }


def clear_business_records(*, actor, flow_id):
    """Delete business data and save its pre-reset summary in one transaction."""
    with transaction.atomic():
        summary = reset_summary()
        audit, created = SystemResetAudit.objects.get_or_create(
            flow_id=flow_id,
            defaults={"actor_username": actor.get_username(), "summary": summary},
        )
        if not created:
            return audit
        for name in RESET_MODEL_NAMES:
            apps.get_model("core", name).objects.all().delete()
        get_user_model().objects.filter(is_superuser=False).delete()
        return audit


def _active_reset(request):
    state = request.session.get(RESET_SESSION_KEY)
    if not isinstance(state, dict):
        return None
    if (state.get("user_id") != request.user.pk
            or state.get("step") not in (1, 2, 3, 4)
            or timezone.now().timestamp() - state.get("started_at", 0) > RESET_TIMEOUT_SECONDS):
        request.session.pop(RESET_SESSION_KEY, None)
        return None
    return state


@require_http_methods(["GET", "POST"])
def reset_system_view(request):
    # admin_view requires active staff; this explicit check also rejects legacy staff owners.
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only an admin can reset the system.")

    state = _active_reset(request)
    form = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "cancel":
            request.session.pop(RESET_SESSION_KEY, None)
            messages.info(request, "System reset cancelled. No records were deleted.")
            return redirect("admin_reset_system")
        if action == "start":
            state = {
                "user_id": request.user.pk, "step": 1, "failures": 0,
                "started_at": timezone.now().timestamp(), "flow_id": str(uuid.uuid4()),
            }
            request.session[RESET_SESSION_KEY] = state
            return redirect("admin_reset_system")
        if state and action == "verify" and state["step"] in (1, 2, 3) and request.POST.get("step") == str(state["step"]):
            form = ResetPasswordForm(request.POST)
            valid_password = form.is_valid()
            if valid_password and request.user.check_password(form.cleaned_data["password"]):
                state["step"] += 1
                state["failures"] = 0
                request.session[RESET_SESSION_KEY] = state
                return redirect("admin_reset_system")
            state["failures"] += 1
            if state["failures"] >= MAX_PASSWORD_FAILURES:
                request.session.pop(RESET_SESSION_KEY, None)
                messages.error(request, "Too many incorrect password attempts. Start again.")
                return redirect("admin_reset_system")
            request.session[RESET_SESSION_KEY] = state
            if valid_password:
                form.add_error("password", "Incorrect admin password.")
        elif state and action == "confirm" and state["step"] == 4 and request.POST.get("step") == "4":
            form = ResetConfirmationForm(request.POST)
            if form.is_valid():
                clear_business_records(actor=request.user, flow_id=state["flow_id"])
                request.session.pop(RESET_SESSION_KEY, None)
                messages.success(request, "Business records were reset. Admin accounts, settings and reset history remain.")
                return redirect("admin:index")
        else:
            messages.error(request, "That reset step is not valid. Start again if your session expired.")
            return redirect("admin_reset_system")

    if form is None and state:
        form = ResetConfirmationForm() if state["step"] == 4 else ResetPasswordForm()
    context = {
        **admin.site.each_context(request),
        "title": "Reset system",
        "state": state,
        "step": state["step"] if state else 0,
        "form": form,
        "preview": reset_summary(),
        "recent_resets": SystemResetAudit.objects.order_by("-performed_at")[:8],
    }
    return TemplateResponse(request, "admin/reset_system.html", context)
