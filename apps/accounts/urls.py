from django.contrib.auth import views as auth_views
from django.db import transaction
from django.urls import path

from . import views
from .forms import LockoutAuthenticationForm

app_name = "accounts"

urlpatterns = [
    # No request transaction: checking a password takes about 0.1 s of pure computing, and on SQLite the transaction
    # would hold the database's only write lock meanwhile - a few people signing in at once made everybody else's saves
    # wait for seconds (audit DB-009, Dec 2026). Each write of a sign-in is complete by itself.
    path("login/", transaction.non_atomic_requests(auth_views.LoginView.as_view(
        template_name="accounts/login.html", redirect_authenticated_user=True,
        authentication_form=LockoutAuthenticationForm)), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),  # POST only (Django 5)
    path("profile/", views.profile, name="profile"),
    path("password/change/", views.PasswordChangeView.as_view(), name="password_change"),
    # users
    path("users/", views.UserListView.as_view(), name="user_list"),
    path("users/new/", views.UserCreateView.as_view(), name="user_create"),
    path("users/<int:pk>/", views.UserDetailView.as_view(), name="user_detail"),
    path("users/<int:pk>/edit/", views.UserUpdateView.as_view(), name="user_update"),
    path("users/<int:pk>/password/", views.user_password_reset, name="user_password_reset"),
    path("users/<int:pk>/toggle-active/", views.user_toggle_active, name="user_toggle_active"),
    # departments
    path("departments/", views.DepartmentListView.as_view(), name="department_list"),
    path("departments/new/", views.DepartmentCreateView.as_view(), name="department_create"),
    path("departments/<int:pk>/edit/", views.DepartmentUpdateView.as_view(), name="department_update"),
    path("departments/<int:pk>/toggle-active/", views.department_toggle_active, name="department_toggle_active"),
    # roles (list, details; new / edit / delete for custom roles)
    path("roles/", views.RoleListView.as_view(), name="role_list"),
    path("roles/new/", views.RoleCreateView.as_view(), name="role_create"),
    path("roles/<int:pk>/", views.RoleDetailView.as_view(), name="role_detail"),
    path("roles/<int:pk>/edit/", views.RoleUpdateView.as_view(), name="role_update"),
    path("roles/<int:pk>/delete/", views.RoleDeleteView.as_view(), name="role_delete"),
]
