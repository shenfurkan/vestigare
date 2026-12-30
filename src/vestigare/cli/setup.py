"""First-run setup. Software installation is confined to this CLI command."""

from pathlib import Path

import click

from vestigare.cli.core import cli
from vestigare.cli.credentials import configure_credentials
from vestigare.cli.research import output
from vestigare.investigations.lifecycle import setup
from vestigare.providers import solver, solver_install


def choose_runtime(interactive: bool) -> tuple[str | None, bool]:
    """Reuse an existing installation before offering a download."""
    configured = solver.configured()
    if configured:
        try:
            path = solver.executable(configured)
        except (ValueError, OSError):
            if interactive:
                click.echo("  The configured executable is missing or cannot be run.")
        else:
            if interactive:
                click.echo(f"  Already configured at {path}")
            return None, False
    if solver.service_url() and solver.service_url() != solver.LOOPBACK:
        if interactive:
            click.echo("  Using the configured FlareSolverr service.")
        return None, False
    if solver.loopback_running():
        if interactive:
            click.echo("  Found a running FlareSolverr service on 127.0.0.1:8191.")
        return None, True
    if solver_install.installed():
        path = solver_install.ensure()
        if interactive:
            click.echo(f"  Found verified FlareSolverr {solver_install.VERSION} in Vestigare's tools.")
        return str(path), False
    found = solver.find_binary()
    if found:
        if not interactive or click.confirm(f"  Use the existing executable at {found}?", default=True):
            return str(found), False
        return None, False
    item = solver_install.release()
    if not item:
        raise ValueError("No native bundle for this platform. Use --flaresolverr-bin or FLARESOLVERR_URL.")
    if interactive:
        click.echo("  No FlareSolverr installation found. It is optional for Sci-Hub.")
        if not click.confirm(
            f"  Download FlareSolverr {solver_install.VERSION} from GitHub ({item.size / 1e6:.0f} MB)?",
            default=True,
        ):
            click.echo("  Skipped. Run vestigare setup again to install it later.")
            return None, False
    path = solver_install.ensure()
    if interactive:
        click.echo(f"  Verified and installed at {path}")
    return str(path), False


@cli.command("setup")
@click.option("--online/--offline", default=None, help="Set the default research network policy.")
@click.option("--install-flaresolverr", is_flag=True, help="Find or install FlareSolverr without prompting.")
@click.option(
    "--flaresolverr-bin",
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help="Use an existing local FlareSolverr executable.",
)
@click.option("--clear-flaresolverr", is_flag=True, help="Forget the saved executable or service.")
@output
def configure(
    project: Path,
    online: bool | None,
    flaresolverr_bin: str | None,
    clear_flaresolverr: bool,
    install_flaresolverr: bool,
) -> dict:
    """Find FlareSolverr, offer installation and collect missing API keys."""
    ctx = click.get_current_context()
    overrides = sum((install_flaresolverr, bool(flaresolverr_bin), clear_flaresolverr))
    if overrides > 1 or (install_flaresolverr and online is False):
        raise ValueError("Choose one FlareSolverr option. Installation requires network access.")
    interactive = (
        not overrides
        and online is None
        and not any(ctx.params.get(k) for k in ("json_output", "jsonl", "non_interactive"))
    )
    use_service = False
    warnings = []
    if interactive:
        click.echo("1/2  Checking for FlareSolverr")
    if interactive or install_flaresolverr:
        try:
            flaresolverr_bin, use_service = choose_runtime(interactive)
        except (ValueError, OSError, RuntimeError) as exc:
            if not interactive:
                raise
            message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            click.echo(f"  FlareSolverr unavailable. {message}")
            warnings.append("FlareSolverr setup did not complete. Rerun vestigare setup to retry.")
    result = setup(online, flaresolverr_bin, clear_flaresolverr, use_service)
    if solver.configured() and (interactive or install_flaresolverr or flaresolverr_bin):
        missing = solver_install.dependencies()
        if missing:
            warnings.append("FlareSolverr may need these Linux system components — " + ", ".join(missing))
    if interactive:
        click.echo("\n2/2  API keys")
        click.echo("  New keys are checked with their respective services.")
        configure_credentials(ctx, only_missing=True)
    return {**result, "warnings": warnings}
