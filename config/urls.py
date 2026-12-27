from django.contrib import admin
from django.contrib.auth import views as auth
from django.urls import include, path

from pets.views import register

urlpatterns = [
    path("admin/", admin.site.urls),
    path(
        "login/",
        auth.LoginView.as_view(template_name="auth.html", redirect_authenticated_user=True),
        name="login",
    ),
    path("logout/", auth.LogoutView.as_view(), name="logout"),
    path("register/", register, name="register"),
    path("", include("reminders.urls")),
    path("medications/", include("medications.urls")),
    path("", include("pets.urls")),
    path("", include("treatment.urls")),
]
