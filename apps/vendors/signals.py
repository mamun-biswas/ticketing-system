from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import VendorDocument


@receiver(post_delete, sender=VendorDocument)
def delete_file_with_record(sender, instance, **kwargs):
    """Remove the stored file after the database row is gone (only once the transaction commits)."""
    if instance.file:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name))
