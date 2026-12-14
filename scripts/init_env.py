"""Create .env from .env.example (or .env.production.example with --production) with a fresh secret key.

Never overwrites an existing .env.
"""
import secrets
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
target = root / ".env"
production = "--production" in sys.argv[1:]
template = root / (".env.production.example" if production else ".env.example")
if target.exists():
    print(".env already exists - leaving it unchanged.")
else:
    lines = template.read_text(encoding="utf-8").splitlines()
    out = []
    for l in lines:
        if l.startswith("DJANGO_SECRET_KEY="):
            l = f"DJANGO_SECRET_KEY={secrets.token_urlsafe(50)}"
        elif l.startswith("DJANGO_ADMIN_URL=") and "<" in l:
            # A hard-to-guess admin path, generated so the template works without editing this line.
            l = f"DJANGO_ADMIN_URL=manage-{secrets.token_hex(6)}/"
        out.append(l)
    target.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"Created .env from {template.name} with a new secret key."
          + (" The Django admin site is at /" + next(l.split("=", 1)[1] for l in out if l.startswith("DJANGO_ADMIN_URL="))
             + ". Now fill in the values marked <...>." if production else ""))
