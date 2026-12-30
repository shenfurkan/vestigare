"""Offline checks that also work when the CLI cannot import a dependency."""

from importlib import import_module
import os

from vestigare import config

REQUIRED = ("requests", "curl_cffi", "bs4", "lxml", "click", "urllib3", "pdfminer", "pathvalidate", "sciverse")


def importable(module: str) -> bool:
    try:
        _ = import_module(module)
    except (ImportError, OSError):
        return False
    return True


def local_checks() -> dict[str, dict[str, bool]]:
    saved = config.stored_credentials()
    names = [name for key, aliases in config.CREDENTIAL_ALIASES.items() for name in (key, *aliases)]
    names.extend(("OPENALEX_API_KEY", "CORE_API_KEY", "OPENAIRE_TOKEN", "OPENCITATIONS_TOKEN", "HTTP_PROXY", "HTTPS_PROXY"))
    credentials = {key: bool((os.getenv(key) or saved.get(key, "")).strip()) for key in names}
    credentials["ANNAS_KEY"] = bool(config.load_config().get("annas_key"))
    return {
        "dependencies": {name: importable(name) for name in REQUIRED},
        "optional_dependencies": {"playwright": importable("playwright")},
        "credentials": credentials,
    }
