from django.urls import path

from . import endpoints, family, views

urlpatterns = [
    path("reminders/", views.reminders, name="reminders"),
    path("reminders/family/<int:pk>/", family.family_settings, name="family_settings"),
    path("telegram/webhook/", endpoints.webhook, name="telegram_webhook"),
    path("telegram/dispatch/", endpoints.dispatch, name="telegram_dispatch"),
]
