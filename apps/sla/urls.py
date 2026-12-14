from django.urls import path

from . import views

app_name = "sla"

urlpatterns = [
    path("", views.OverviewView.as_view(), name="overview"),
    path("run-check/", views.run_check, name="run_check"),
    path("policies/", views.PolicyListView.as_view(), name="policy_list"),
    path("policies/new/", views.PolicyCreateView.as_view(), name="policy_create"),
    path("policies/<int:pk>/", views.PolicyDetailView.as_view(), name="policy_detail"),
    path("policies/<int:pk>/edit/", views.PolicyUpdateView.as_view(), name="policy_update"),
    path("policies/<int:pk>/toggle-active/", views.policy_toggle, name="policy_toggle"),
    path("policies/<int:pk>/rules/new/", views.RuleCreateView.as_view(), name="rule_create"),
    path("rules/<int:pk>/edit/", views.RuleUpdateView.as_view(), name="rule_update"),
    path("rules/<int:pk>/toggle-active/", views.rule_toggle, name="rule_toggle"),
    path("calendars/", views.CalendarListView.as_view(), name="calendar_list"),
    path("calendars/new/", views.CalendarCreateView.as_view(), name="calendar_create"),
    path("calendars/<int:pk>/", views.CalendarDetailView.as_view(), name="calendar_detail"),
    path("calendars/<int:pk>/edit/", views.CalendarUpdateView.as_view(), name="calendar_update"),
    path("calendars/<int:pk>/holidays/add/", views.holiday_add, name="holiday_add"),
    path("holidays/<int:pk>/remove/", views.holiday_remove, name="holiday_remove"),
]
