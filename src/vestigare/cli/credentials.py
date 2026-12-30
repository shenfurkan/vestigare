import asyncio
import os

import click

from vestigare.cli.core import cli
from vestigare import config
from vestigare.config import CREDENTIAL_NAMES, save_credentials, stored_credentials
from vestigare.providers.http import http_get

CHECK_TIMEOUT_SECONDS = 20


def _bearer_get(url, token, **params):
    return http_get(
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}"},
        timeout=CHECK_TIMEOUT_SECONDS,
        allow_redirects=False,
    ).status_code


def _check_scix(token):
    from vestigare.providers.ads import ADS_SEARCH_API

    return _bearer_get(ADS_SEARCH_API, token, q="bibcode:2021MNRAS.500.5088C", rows=1, fl="bibcode") == 200


def _check_mineru(token):
    from vestigare.conversion.api import MINERU_DEFAULT_API_URL

    # An unknown batch id is answered 200 for a valid key and 401 for an invalid one; no job starts.
    url = f"{MINERU_DEFAULT_API_URL}/v4/extract-results/batch/00000000-0000-0000-0000-000000000000"
    return _bearer_get(url, token) == 200


def _check_sciverse(token):
    from vestigare.providers.sciverse import call_sciverse

    try:
        asyncio.run(call_sciverse("list_catalog", token=token, timeout=CHECK_TIMEOUT_SECONDS))
    except Exception as error:  # the SDK raises its HTTP client's status error
        if getattr(getattr(error, "response", None), "status_code", None) in (401, 403):
            return False
        raise
    return True


PROVIDERS = {
    "SCIX_API_TOKEN": ("SciX/ADS", "https://scixplorer.org/user/settings/token", _check_scix),
    "SCIVERSE_API_TOKEN": ("Sciverse", "https://sciverse.space/tokens", _check_sciverse),
    "MINERU_API_TOKEN": ("MinerU", "https://mineru.net/apiManage/token", _check_mineru),
}


def _check(name: str, token: str) -> bool | str:
    """True or False from the provider, or the error text when it cannot be reached."""
    label, _url, check = PROVIDERS[name]
    click.echo(f"  Checking with {label}...", nl=False)
    try:
        valid = check(token)
    except Exception as error:  # the provider call is the boundary; its failure is reported
        click.echo(" could not reach it.")
        return type(error).__name__
    click.echo(" accepted." if valid else " rejected.")
    return valid


ALIASES = {
    "SCIX_API_TOKEN": ("ADS_API_TOKEN", "ADS_TOKEN"),
    "SCIVERSE_API_TOKEN": ("SCIVERSE_API_KEY",),
    "MINERU_API_TOKEN": ("MINERU_API_KEY",),
}


def configure_credentials(ctx: click.Context, *, status: bool = False, only_missing: bool = False) -> None:
    """Share hidden key entry between the setup wizard and standalone login."""
    stored = stored_credentials()
    for name in CREDENTIAL_NAMES:
        label, url, _ = PROVIDERS[name]
        names = (name, *ALIASES[name])
        exported = any(
            os.environ.get(k, "").strip() and k not in ctx.obj["stored_credentials"] for k in names
        )
        existing = next((stored[k] for k in names if stored.get(k)), None)
        source = "environment" if exported else "saved" if existing else "not set"
        if status:
            click.echo(f"  {label:<9} {name:<20} {source}")
            continue
        click.echo(f"\n{label} ({name})")
        if exported or (only_missing and existing):
            click.echo(f"  Already configured ({source}).")
            continue
        if existing and _check(name, existing) is True:
            click.echo("  The saved key works.")
            continue
        click.echo(f"  Get a key at {url}")
        while True:
            token = click.prompt(
                "  Paste the key (hidden) or press Enter to skip",
                default="",
                show_default=False,
                hide_input=True,
            ).strip()
            if token.lower() in ("", "skip"):
                click.echo("  Skipped.")
                break
            result = _check(name, token)
            if result is False:
                click.echo("  That key was rejected. Paste it again or press Enter to skip.")
                continue
            if result is not True and not click.confirm(
                "  Save this key without verification?", default=False
            ):
                break
            stored[name] = token
            save_credentials(stored)
            click.echo("  Saved.")
            break
    if stored and not status:
        click.echo(f"\nSaved keys are in {config.CREDENTIALS_FILE}.")


@cli.command()
@click.option("--status", is_flag=True, help="Only show which keys are set and where from.")
@click.pass_context
def login(ctx: click.Context, status: bool) -> None:
    """Save your API keys once, checking each with its provider."""
    configure_credentials(ctx, status=status)
