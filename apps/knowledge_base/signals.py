"""Signals sent by knowledge-base services (notifications listen)."""
from django.dispatch import Signal

article_submitted = Signal()  # article, actor        (sent for review)
article_published = Signal()  # article, actor
article_returned = Signal()   # article, actor        (sent back to the author)
