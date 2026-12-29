"""Roles available only in the launcher's loopback demo."""

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_not_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

NAMES = ("demo_owner", "demo_family")
TAG = "Учебный пример Лапки"


@login_not_required
@never_cache
@require_http_methods(["GET", "POST"])
def demo_login(request):
    if not (
        getattr(settings, "LOCAL_DEMO", False)
        and settings.DEBUG
        and request.META.get("REMOTE_ADDR") in {"127.0.0.1", "::1"}
    ):
        raise Http404
    if request.user.is_authenticated:
        return redirect("today")
    if request.method == "POST":
        name = request.POST.get("role")
        if name not in NAMES:
            raise Http404
        user = get_object_or_404(
            get_user_model(),
            username=name,
            first_name=TAG,
            is_active=True,
            is_staff=False,
            is_superuser=False,
        )
        if user.has_usable_password():
            raise Http404
        login(request, user)
        return redirect("today")
    return render(request, "auth.html", {"demo": True})
