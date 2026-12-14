from django.urls import path

from . import views

app_name = "incidents"

urlpatterns = [
    path("", views.IncidentListView.as_view(), name="incident_list"),
    path("new/", views.incident_create, name="incident_create"),
    path("<int:pk>/", views.IncidentDetailView.as_view(), name="incident_detail"),
    path("<int:pk>/edit/", views.incident_edit, name="incident_edit"),
    path("<int:pk>/documentation/", views.incident_document, name="incident_document"),
    path("<int:pk>/assign/", views.incident_assign, name="incident_assign"),
    path("<int:pk>/take/", views.incident_take, name="incident_take"),
    path("<int:pk>/status/", views.incident_status, name="incident_status"),
    path("<int:pk>/updates/", views.incident_update_add, name="incident_update_add"),
    path("<int:pk>/link/", views.incident_link, name="incident_link"),
    path("<int:pk>/unlink/<int:ticket_pk>/", views.incident_unlink, name="incident_unlink"),
    path("from-ticket/<int:ticket_pk>/link/", views.ticket_link_incident, name="ticket_link_incident"),
]
