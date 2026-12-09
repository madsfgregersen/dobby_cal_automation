"""Keep the public run logs free of personal and customer details.

This repository is public, and so are its GitHub Actions run logs. Every log
line in every job passes through redact() before it is printed:

* links (meeting links, API URLs with calendar addresses in them) -> <link>
* Dobby e-mail addresses -> first letter only, e.g. m…@dobby.io
* any other e-mail address -> <external email>

Callers must still never put meeting titles, customer names or customer
domains into a log message: redact() cannot recognise those.
"""
import re

INTERNAL_DOMAINS = {"dobby.io"}

_URL = re.compile(r"https?://\S+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+(?:@|%40)([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")


def _mask_email(m):
    domain = m.group(1).lower()
    if domain in INTERNAL_DOMAINS:
        return f"{m.group(0)[0]}…@{domain}"
    return "<external email>"


def redact(text):
    text = _URL.sub("<link>", str(text))
    return _EMAIL.sub(_mask_email, text)
