from django.urls import path

from . import views

urlpatterns = [
    path("", views.catalog, name="medications"),
    path("search/", views.suggest, name="medication_search"),
    path("propose/", views.propose, name="medication_propose"),
    path("<int:pk>/photo/<str:digest>.webp", views.medication_photo, name="medication_photo"),
    path("<int:pk>/", views.detail, name="medication"),
]
