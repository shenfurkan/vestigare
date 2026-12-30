import json
import logging
import sys
import click
from vestigare import __version__
from vestigare.config import load_stored_credentials
from vestigare.local.click_cli import local_command



def _setup_logging(verbose: bool, quiet: bool):
    level = logging.WARNING
    if verbose:
        level = logging.DEBUG
    elif quiet:
        level = logging.ERROR
    else:
        level = logging.INFO

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    ))
    root = logging.getLogger("vestigare")
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)
    root.propagate = False

class AgentGroup(click.Group):
    """Keep Click parsing failures machine readable on structured command routes."""

    def main(self, args: list[str] | None = None, **kwargs: object) -> object:
        argv = list(sys.argv[1:] if args is None else args)
        structured = "--json" in argv or "--jsonl" in argv
        if not structured or not kwargs.get("standalone_mode", True):
            return super().main(args=argv, **kwargs)
        kwargs["standalone_mode"] = False
        try:
            code = super().main(args=argv, **kwargs)
        except click.ClickException as exc:
            click.echo(json.dumps({"schema_version": "1.0", "status": "error",
                                    "error": {"code": "invalid_input" if exc.exit_code == 2 else "operation_failed",
                                              "message": exc.format_message(),
                                              "recovery": "Use --help to check the command and arguments"}}))
            code = exc.exit_code
        except click.Abort:
            code = 130
        raise SystemExit(code or 0)


@click.group(cls=AgentGroup, commands={"local": local_command}, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-V", "--version")
@click.option("-v", "--verbose", is_flag=True, help="Verbose debug logging")
@click.option("-q", "--quiet", is_flag=True, help="Suppress all output except errors")
@click.pass_context
def cli(ctx, verbose, quiet):
    _setup_logging(verbose, quiet)
    ctx.ensure_object(dict)
    try:
        ctx.obj["stored_credentials"] = load_stored_credentials()
    except (ValueError, OSError) as exc:
        raise click.ClickException("Cannot read credentials.json. Check file permissions and JSON syntax.") from exc
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet

def main():
    cli()
