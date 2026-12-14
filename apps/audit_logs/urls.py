from django.urls import path

from . import views

app_name = "audit_logs"

urlpatterns = [
    path("", views.AuditLogListView.as_view(), name="log_list"),
    path("<int:pk>/", views.AuditLogDetailView.as_view(), name="log_detail"),
    path("logins/", views.LoginHistoryListView.as_view(), name="login_list"),
]
