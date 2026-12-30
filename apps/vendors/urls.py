from django.urls import path

from . import views

app_name = "vendors"

urlpatterns = [
    path("", views.VendorListView.as_view(), name="vendor_list"),
    path("new/", views.VendorCreateView.as_view(), name="vendor_create"),
    path("<int:pk>/", views.VendorDetailView.as_view(), name="vendor_detail"),
    path("<int:pk>/edit/", views.VendorUpdateView.as_view(), name="vendor_update"),
    # contacts
    path("<int:pk>/contacts/new/", views.ContactCreateView.as_view(), name="contact_create"),
    path("contacts/<int:pk>/edit/", views.ContactUpdateView.as_view(), name="contact_update"),
    path("contacts/<int:pk>/toggle-active/", views.contact_toggle_active, name="contact_toggle_active"),
    # services
    path("<int:pk>/services/new/", views.ServiceCreateView.as_view(), name="service_create"),
    path("services/<int:pk>/edit/", views.ServiceUpdateView.as_view(), name="service_update"),
    path("services/<int:pk>/toggle-active/", views.service_toggle_active, name="service_toggle_active"),
    # contracts
    path("contracts/", views.ContractListView.as_view(), name="contract_list"),
    path("<int:pk>/contracts/new/", views.ContractCreateView.as_view(), name="contract_create"),
    path("contracts/<int:pk>/", views.ContractDetailView.as_view(), name="contract_detail"),
    path("contracts/<int:pk>/edit/", views.ContractUpdateView.as_view(), name="contract_update"),
    # documents
    path("<int:pk>/documents/new/", views.DocumentCreateView.as_view(), name="document_create"),
    path("documents/<int:pk>/edit/", views.DocumentUpdateView.as_view(), name="document_update"),
    path("documents/<int:pk>/toggle-active/", views.document_toggle_active, name="document_toggle_active"),
    path("documents/<int:pk>/preview/", views.document_preview, name="document_preview"),
    path("documents/<int:pk>/download/", views.document_download, name="document_download"),
]
