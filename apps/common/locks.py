"""Lock a record before checking and changing it (audit DB-010, Dec 2026).

PostgreSQL lets two requests work on the same ticket at the same moment: both read it, both pass the check ("not
assigned yet") and both save - the second one overwrites the first without a word. Every action that checks a record
and then changes it therefore starts with `lock_and_refresh(record)`: the second request waits until the first has
committed, then sees the new values and gets the normal message. SQLite has one writer at a time and ignores the lock.

Call it inside `transaction.atomic()`; the lock is held until the transaction ends.
"""


def lock_and_refresh(instance):
    """Lock the row of `instance` and reload its values in place (one query); returns `instance`.

    Unsaved changes on the object are lost - call it before changing anything. Related objects that are already loaded
    stay loaded when they are still the right ones, so this costs no further queries.
    `no_key=True` (PostgreSQL FOR NO KEY UPDATE): other transactions may still add rows that point to the record -
    history, comments, notifications. A plain FOR UPDATE would block them and can end in a deadlock with the SLA check,
    which changes a ticket's SLA first and then writes its history."""
    relations = [f for f in instance._meta.concrete_fields if f.is_relation and f.is_cached(instance)]
    loaded = [(f, f.get_cached_value(instance)) for f in relations]
    instance.refresh_from_db(from_queryset=type(instance)._base_manager.select_for_update(no_key=True))
    for field, related in loaded:
        if getattr(instance, field.attname) == (related.pk if related is not None else None):
            field.set_cached_value(instance, related)
    return instance
