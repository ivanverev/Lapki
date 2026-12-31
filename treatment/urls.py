from django.urls import path

from . import prescriptions as rx
from . import views

urlpatterns = [
    path("", views.today, name="today"),
    path("calendar/", views.calendar, name="calendar"),
    path("intakes/<int:pk>/", views.intake, name="intake"),
    path("intakes/<int:pk>/state/", views.intake_state, name="intake_state"),
    path("intakes/<int:pk>/undo/", views.undo_intake, name="undo_intake"),
    path("intakes/<int:pk>/correct/", views.correct_intake, name="correct_intake"),
    path("pets/<int:pk>/corrections/", views.correction_log, name="correction_log"),
    path("pets/<int:pet_id>/courses/new/", rx.course, name="new_course"),
    path("pets/<int:pk>/history/", views.archived_history, name="archived_history"),
    path("courses/<int:pk>/delete/", rx.delete_course, name="delete_course"),
    path("courses/<int:pk>/edit/", rx.course, name="edit_course"),
    path("courses/<int:course_id>/new/", rx.draft, name="new_rx"),
    path("prescriptions/<int:pk>/", rx.rx, name="rx"),
    path("prescriptions/<int:pk>/edit/", rx.draft, name="edit_rx"),
    path("prescriptions/<int:pk>/publish/", rx.change, {"action": "publish"}, name="publish"),
    path("prescriptions/<int:pk>/close/", rx.change, {"action": "close"}, name="close"),
    path("pets/<int:pk>/report/", views.report, name="report"),
    path("pets/<int:pk>/report/download/<str:extension>/", views.export, name="export_report"),
    path("pets/<int:pk>/report/print/", views.report, {"printing": True}, name="print_report"),
]
