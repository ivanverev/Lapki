from django.conf import settings
from django.contrib import admin
from django.contrib.auth import views as auth
from django.urls import include, path

from pets.identity import LoginForm
from pets.views import register, time_settings
from treatment.demo import demo_login

local_demo = getattr(settings, "LOCAL_DEMO", False)

urlpatterns = [
    path("settings/time/", time_settings, name="time_settings"),
    path("admin/", admin.site.urls),
    path(
        "login/",
        demo_login
        if local_demo
        else auth.LoginView.as_view(
            authentication_form=LoginForm,
            template_name="auth.html",
            redirect_authenticated_user=True,
        ),
        name="login",
    ),
    path("logout/", auth.LogoutView.as_view(), name="logout"),
    path("register/", demo_login if local_demo else register, name="register"),
    path("", include("reminders.urls")),
    path("medications/", include("medications.urls")),
    path("", include("pets.urls")),
    path("", include("treatment.urls")),
]
