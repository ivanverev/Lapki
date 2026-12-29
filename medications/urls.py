from django.urls import path

from . import on_demand, views

urlpatterns = [
    path("", views.catalog, name="medications"),
    path("registry/<int:number>/", views.load_registry_page, name="medication_load_page"),
    path("search/", views.suggest, name="medication_search"),
    path("propose/", views.propose, name="medication_propose"),
    path("<int:pk>/lookup/", on_demand.lookup, name="medication_lookup"),
    path("<int:pk>/photo/<str:digest>.webp", views.medication_photo, name="medication_photo"),
    path("<int:pk>/", views.detail, name="medication"),
]
