from django.urls import path

from . import views

urlpatterns = [
    path("pets/", views.pets, name="pets"),
    path("pets/new/", views.edit_pet, name="new_pet"),
    path("pets/<int:pk>/", views.pet, name="pet"),
    path("pets/<int:pk>/photo/", views.pet_photo, name="pet_photo"),
    path("pets/<int:pk>/edit/", views.edit_pet, name="edit_pet"),
    path("pets/<int:pk>/delete/", views.delete_pet, name="delete_pet"),
    path("pets/<int:pk>/revoke/<int:member>/", views.revoke, name="revoke"),
    path("diary/", views.pets, {"section": "diary"}, name="diaries"),
    path("reports/", views.pets, {"section": "reports"}, name="reports"),
    path("pets/<int:pk>/diary/", views.diary, name="diary"),
    path("pets/<int:pk>/diary/new/", views.observation, name="observe"),
    path("pets/<int:pk>/diary/<int:entry>/", views.observation, name="edit_observation"),
]
