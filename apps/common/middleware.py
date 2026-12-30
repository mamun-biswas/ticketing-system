"""Request transactions for saving requests only (technical audit ARCH-001, Dec 2026).

Before: `ATOMIC_REQUESTS = True` wrapped every view in a transaction. With SQLite's `transaction_mode = IMMEDIATE` that
took the database's single write lock at the start of *every* request, so page views queued behind each other and
behind saves (p95 about 1.4 s with 6 people working at once instead of about 0.5 s).

Now: for requests that can change data (POST, PUT, PATCH, DELETE) this middleware calls the view inside
`transaction.atomic()` - the same boundary Django uses for ATOMIC_REQUESTS (`BaseHandler.make_view_atomic`): the view
call only; template rendering and error pages happen after the transaction has ended. A change and its audit entry are
saved together or not at all, the write lock is still taken at the start (IMMEDIATE), and an exception from the view
(including Http404 / PermissionDenied) rolls everything back.

Page views (GET, HEAD, OPTIONS, TRACE) run without a request transaction. They only read, apart from a few
single-statement writes (knowledge-base view counter, marking a notification read when it is opened, audit entries
for downloads, previews and exports), which commit on their own.

Slow work does not belong in this transaction (audit DB-009, 25 Dec 2026): on SQLite it holds the only write lock, so
everybody else's saves wait. Views that check passwords, scan uploads or run long jobs are marked
`@transaction.non_atomic_requests`, do the slow part first and open `transaction.atomic()` for the changes themselves.

Rule for new code: a GET view must not depend on a request transaction. If it needs several writes that belong
together, wrap them in `transaction.atomic()` (or do them in a POST view). Keep this middleware LAST in MIDDLEWARE: it
returns the view's response itself, so view middleware listed after it would never run.
"""
from django.db import DEFAULT_DB_ALIAS, transaction

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


class WriteRequestTransactionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method in SAFE_METHODS:
            return None  # Django calls the view normally, outside any request transaction
        if DEFAULT_DB_ALIAS in getattr(view_func, "_non_atomic_requests", set()):
            return None  # honours transaction.non_atomic_requests, as ATOMIC_REQUESTS did
        with transaction.atomic(using=DEFAULT_DB_ALIAS):
            return view_func(request, *view_args, **view_kwargs)


# ------------------------------------------------------------------ Content-Security-Policy (audit SEC-002, Dec 2026)
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self'",                    # no inline scripts or eval: an injected <script> cannot run
    "style-src 'self' 'unsafe-inline'",     # a few style="width: N%" meters and the preview page's <style>
    "img-src 'self' data: blob:",           # chosen/pasted pictures and previews
    "font-src 'self'",
    "connect-src 'self'",
    "worker-src 'self' blob:",              # PDF preview worker (pdf.js)
    "frame-src 'self' blob:",               # Word/text previews in a sandboxed frame
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",               # same as X-Frame-Options: DENY
))


POLICY_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml")


class ContentSecurityPolicyMiddleware:
    """Adds the Content-Security-Policy header (CSP_MODE: enforce / report-only / off) to documents that could run
    scripts (HTML, SVG, XML). Files, images and PDFs are left as they were: a policy on a PDF stops the browser's
    built-in PDF viewer, so PDF previews deliberately have none. Responses that already set their own policy
    (attachment previews: sandbox, no scripts) keep it. Place it after WhiteNoise: static files need no policy."""

    def __init__(self, get_response):
        from django.conf import settings

        self.get_response = get_response
        mode = getattr(settings, "CSP_MODE", "enforce")
        self.header = {"enforce": "Content-Security-Policy",
                       "report-only": "Content-Security-Policy-Report-Only"}.get(mode)

    def __call__(self, request):
        response = self.get_response(request)
        content_type = response.get("Content-Type", "").split(";")[0].strip().lower()
        if (self.header and content_type in POLICY_CONTENT_TYPES and "Content-Security-Policy" not in response
                and self.header not in response):
            response[self.header] = CONTENT_SECURITY_POLICY
        return response


class SlowRequestLogMiddleware:
    """Writes one WARNING line for every request slower than SLOW_REQUEST_MS (Phase 4 monitoring, Dec 2026).

    Logged: method, path (without the query string - search words may contain personal data), status, duration and
    the user's id. 0 (default) switches it off; the middleware then removes itself from the chain (no cost)."""

    def __init__(self, get_response):
        from django.conf import settings
        from django.core.exceptions import MiddlewareNotUsed

        self.get_response = get_response
        self.limit_ms = getattr(settings, "SLOW_REQUEST_MS", 0)
        if self.limit_ms <= 0:
            raise MiddlewareNotUsed()

    def __call__(self, request):
        import logging
        import time

        started = time.perf_counter()
        response = self.get_response(request)
        elapsed = (time.perf_counter() - started) * 1000
        if elapsed >= self.limit_ms:
            user = getattr(request, "user", None)
            logging.getLogger("apps.requests").warning(
                "Slow request: %s %s -> %s in %.0f ms (user %s)", request.method, request.path,
                getattr(response, "status_code", "?"), elapsed,
                user.pk if user is not None and user.is_authenticated else "-")
        return response
