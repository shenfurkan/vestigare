"""Browser identities supplied by curl_cffi impersonation profiles."""

import random


# curl_cffi generates matching TLS, HTTP/2 and header fingerprints for each target.
IMPERSONATE_TARGETS = ("chrome", "chrome", "chrome", "safari", "firefox")


def get_browser_profile() -> str:
    return random.choice(IMPERSONATE_TARGETS)  # nosec B311 - browser profile selection is not cryptographic


def get_session_profile() -> str:
    return get_browser_profile()


def rotate_user_agent() -> str:
    return get_browser_profile()


def get_default_headers() -> dict:
    return {}
