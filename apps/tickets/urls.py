from django.urls import path

from . import views, views_attachments, views_categories

app_name = "tickets"

urlpatterns = [
    path("", views.TicketListView.as_view(), name="ticket_list"),
    path("new/", views.ticket_create, name="ticket_create"),
    path("bulk/", views.ticket_bulk, name="ticket_bulk"),
    path("requesters/", views.requester_search, name="requester_search"),
    path("assignees/", views.assignee_search, name="assignee_search"),
    path("<int:pk>/", views.TicketDetailView.as_view(), name="ticket_detail"),
    path("<int:pk>/edit/", views.ticket_edit, name="ticket_edit"),
    path("<int:pk>/assign/", views.ticket_assign, name="ticket_assign"),
    path("<int:pk>/take/", views.ticket_take, name="ticket_take"),
    path("<int:pk>/approve/", views.ticket_approve, name="ticket_approve"),
    path("<int:pk>/reject/", views.ticket_reject, name="ticket_reject"),
    path("<int:pk>/status/", views.ticket_status, name="ticket_status"),
    path("<int:pk>/comments/", views.ticket_comment, name="ticket_comment"),
    path("attachments/<int:pk>/download/", views_attachments.attachment_download, name="attachment_download"),
    path("attachments/<int:pk>/preview/", views_attachments.attachment_preview, name="attachment_preview"),
    path("categories/", views_categories.CategoryListView.as_view(), name="category_list"),
    path("categories/new/", views_categories.CategoryCreateView.as_view(), name="category_create"),
    path("categories/<int:pk>/edit/", views_categories.CategoryUpdateView.as_view(), name="category_update"),
    path("categories/<int:pk>/toggle-active/", views_categories.category_toggle_active, name="category_toggle_active"),
]
