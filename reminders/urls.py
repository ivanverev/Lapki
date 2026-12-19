from django.urls import path

from . import endpoints, views

urlpatterns = [
    path("reminders/", views.reminders, name="reminders"),
    path("telegram/webhook/", endpoints.webhook, name="telegram_webhook"),
    path("telegram/dispatch/", endpoints.dispatch, name="telegram_dispatch"),
]
