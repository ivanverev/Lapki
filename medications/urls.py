from django.urls import path

from . import views

urlpatterns = [
    path("", views.catalog, name="medications"),
    path("search/", views.suggest, name="medication_search"),
    path("<int:pk>/", views.detail, name="medication"),
]
