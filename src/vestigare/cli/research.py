"""Click front end for investigations and installation management."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
import json
from pathlib import Path

import click

from vestigare.citations import verification
from vestigare.citations.verification_report import format_verification
from vestigare.cli.core import cli
from vestigare.investigations.lifecycle import maintenance, package
from vestigare.investigations.planning import BUDGETS, MODES, BRANCHES
from vestigare.investigations.service import execute, serve, view
from vestigare.investigations.storage import Project
from vestigare.providers.research import PROVIDERS


def human(data: dict) -> str:
    if "retracted" in data and "sources" in data:
        return format_verification(data)
    if "summary" in data and "run_id" in data:
        lines = [
            f"{data['run_id']}  {data['status']}",
            data["query"],
            " · ".join(f"{k.replace('_', ' ')} {v}" for k, v in data["summary"].items()),
        ]
        if data.get("retention"):
            lines.append(" · ".join(f"{k.replace('_', ' ')} {v}" for k, v in data["retention"].items()))
        for p in data.get("papers", []):
            if p["selected"]:
                lines.append(f"  {p['id']}  {p['title']}")
        lines.extend(f"Gap — {s}" for s in data["gaps"])
        lines.append(f"Dossier  {data['artifacts']['directory']}")
        return "\n".join(lines)
    if "configured" in data and "home" in data:
        lines = [f"Setup complete. Settings saved in {data['home']}."]
        lines.extend(data.get("warnings", []))
        lines.append('Try vestigare research "orbital decay" --online')
        return "\n".join(lines)
    if "content" in data:
        return data["content"]
    if "examples" in data:
        return "\n".join(data["examples"])
    return json.dumps(data, indent=2, ensure_ascii=False)


def output(fn: Callable) -> Callable:
    @click.option(
        "--project", type=click.Path(path_type=Path, file_okay=False), default=Path("."), help="Project root."
    )
    @click.option("--json", "json_output", is_flag=True, help="Emit one JSON object.")
    @click.option("--jsonl", is_flag=True, help="Stream decisions and the final result.")
    @click.option("--detail", type=click.Choice(["compact", "standard", "detailed"]), default="standard")
    @click.option("--non-interactive", is_flag=True, help="Run without prompts.")
    @wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> None:
        json_output = bool(kwargs.pop("json_output", False))
        jsonl = bool(kwargs.pop("jsonl", False))
        detail = str(kwargs.pop("detail", "standard"))
        _ = kwargs.pop("non_interactive", None)
        if jsonl and json_output:
            raise click.UsageError("Choose either --json or --jsonl")
        if jsonl and fn.__name__ in {"research", "discover", "find", "resume", "refresh", "continue"}:
            kwargs["event"] = lambda event: click.echo(json.dumps(event, ensure_ascii=False))
        try:
            result = view(fn(*args, **kwargs), detail)
        except click.ClickException:
            raise
        except Exception as exc:
            code = (
                "invalid_input"
                if isinstance(exc, (TypeError, ValueError, KeyError))
                else "not_found"
                if isinstance(exc, (LookupError, FileNotFoundError))
                else "operation_failed"
            )
            message = (
                str(exc) if isinstance(exc, (ValueError, LookupError, RuntimeError)) else type(exc).__name__
            )
            if not json_output and not jsonl:
                raise click.ClickException(message) from exc
            click.echo(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "status": "error",
                        "error": {
                            "code": code,
                            "message": message,
                            "recovery": "Check arguments, project, credentials and runs list",
                        },
                    }
                )
            )
            raise click.exceptions.Exit(1) from exc
        if jsonl:
            result = {"event": "result", "result": result}
        click.echo(json.dumps(result, ensure_ascii=False) if json_output or jsonl else human(result))

    return wrapper


def options(fn: Callable) -> Callable:
    if fn.__name__ != "find":
        fn = click.option(
            "--include-shadow/--oa-only",
            default=None,
            help="Try Sci-Hub and Anna's Archive by verified DOI after public PDF routes (default).",
        )(fn)
    for option in reversed(
        [
            click.option("--depth", type=click.Choice(BUDGETS), default="standard", show_default=True),
            click.option(
                "--provider",
                "providers",
                multiple=True,
                type=click.Choice(PROVIDERS),
                help="Allow only named providers. Repeatable.",
            ),
            click.option(
                "--online/--offline",
                default=None,
                help="Allow sending the question and derived search terms and identifiers.",
            ),
            click.option(
                "--mineru-fallback",
                is_flag=True,
                help="Allow hosted MinerU uploads of retrieved public PDFs when original TeX is unavailable.",
            ),
            click.option("--measurement"),
            click.option("--object", "object_name"),
            click.option("--like", multiple=True),
            click.option("--exclude-similar", multiple=True),
            click.option("--source", multiple=True, type=click.Path(exists=True, dir_okay=False)),
            click.option("--bibliography", type=click.Path(exists=True, dir_okay=False)),
            click.option("--disable", multiple=True, type=click.Choice(BRANCHES)),
            click.option(
                "--ads-operator",
                type=click.Choice(["useful", "instructive", "reviews", "trending", "similar"]),
            ),
            click.option(
                "--vectors", type=click.Path(exists=True, dir_okay=False), help="Local JSON word vectors."
            ),
            click.option("--model", help="Installed local Ollama model for terminology."),
            *[
                click.option("--" + name, type=click.IntRange(0))
                for name in (
                    "max-requests",
                    "max-candidates",
                    "max-full-text",
                    "provider-limit",
                    "year-from",
                    "year-to",
                )
            ],
            click.option("--max-seconds", type=click.FloatRange(0), default=180),
            click.option(
                "--max-storage", type=click.IntRange(0), default=100_000_000, help="Retained input bytes."
            ),
            click.option(
                "--max-cost", type=click.FloatRange(0), default=0, help="Explicit estimated USD allowance."
            ),
            click.option("--select", type=click.IntRange(1), default=20),
        ]
    ):
        fn = option(fn)
    return fn


@cli.command()
@click.argument("query", required=False)
@options
@output
def research(**params: object) -> dict:
    """Investigate a question or bibliography and retain a research dossier."""
    return execute("research", **params)


@cli.command()
@click.argument("query")
@options
@output
def find(**params: object) -> dict:
    """Search without expansion or full-text acquisition."""
    return execute("find", **params)


@cli.command()
@click.argument("kind", type=click.Choice(MODES))
@click.argument("query")
@options
@output
def discover(**params: object) -> dict:
    """Start with an object, instrument, dataset, software, repository or project."""
    return execute("discover", **params)


def register(
    group: click.Group,
    name: str,
    description: str,
    *arguments: str,
    operation: str | None = None,
    **defaults: object,
) -> None:
    def run(**params: object) -> dict:
        return execute(operation or name, **defaults, **params)

    run.__name__ = name
    cmd = output(run)
    for argument in reversed(arguments):
        cmd = click.argument(argument)(cmd)
    group.command(name, help=description)(cmd)


register(cli, "capabilities", "Describe operations, budgets and provider readiness.")
register(cli, "schema", "Show the JSON input schema of an operation.", "name")
register(cli, "examples", "Show sample research commands.")
register(cli, "status", "Inspect installation and storage offline.")
register(cli, "read", "Read retained passages for one paper.", "identifier")
register(cli, "compare", "Compare two retained evidence records.", "identifier", "other")
register(cli, "related", "Explore nearby graph nodes.", "identifier")
register(cli, "diff", "Compare two snapshots.", "before", "after")
register(cli, "gaps", "List unanswered questions and next steps.", "run_id")
register(cli, "resume", "Resume a checkpoint or open a saved snapshot.", "run_id")
register(cli, "continue", "Use selected records as seeds in a child investigation.", "run_id")
register(cli, "refresh", "Rerun a saved plan and compare changes.", "run_id")


@cli.command()
@click.argument("identifier", required=False)
@click.option(
    "--artifact", type=click.Path(exists=True, path_type=Path),
    help="Compare a downloaded PDF, sidecar, provenance receipt or run snapshot against live metadata.",
)
@click.option(
    "--timeout", type=click.FloatRange(min=0.1), default=verification.VERIFY_TIMEOUT_SECONDS,
    show_default=True, help="Request deadline in seconds per source.",
)
@output
def verify(identifier: str | None, artifact: Path | None, timeout: float, project: Path) -> dict[str, object]:
    """Verify retractions, corrections and versions for one identifier or artifact."""
    if not identifier and not artifact:
        raise click.UsageError("Provide an identifier or --artifact PATH")
    return execute("verify", project=project, identifier=identifier, artifact=artifact, timeout=timeout)


@cli.command()
@click.argument("run_id")
@click.option("--format", "fmt", type=click.Choice(["json", "bibtex", "csv", "markdown"]), default="bibtex")
@output
def export(run_id: str, fmt: str, project: Path) -> dict:
    """Print a dossier artifact."""
    return execute("export", project=project, run_id=run_id, format=fmt)


@cli.command()
@click.argument("run_id")
@click.argument("identifier")
@click.argument("note")
@click.option("--reject", is_flag=True)
@output
def annotate(**params: object) -> dict:
    """Save a note or rejection reason for future runs."""
    return execute("annotate", **params)


@cli.group()
def graph() -> None:
    """Search and explore the project graph offline."""


for mode in ("related", "references", "citations", "lineage", "search"):
    register(graph, mode, "Inspect saved " + mode + ".", "identifier", operation="graph", action=mode)
register(
    graph,
    "shared-references",
    "Find references in common.",
    "identifier",
    "other",
    operation="graph",
    action="shared-references",
)


@cli.group()
def runs() -> None:
    """Manage investigations."""


register(runs, "list", "List saved and interrupted investigations.", operation="runs")


@runs.command()
@click.argument("run_id")
@click.option("--apply", is_flag=True, help="Delete after ownership and checksum checks.")
@output
def delete(project: Path, run_id: str, apply: bool) -> dict:
    """Preview deletion of one managed snapshot."""
    return Project(project).delete(run_id, apply)


@cli.group()
def watch() -> None:
    """Maintain saved questions with an external scheduler."""


@watch.command()
@click.argument("query")
@options
@output
def add(**params: object) -> dict:
    """Save a question and per-update limits."""
    return execute("watch", action="add", **params)


register(watch, "update", "Refresh saved questions.", operation="watch", action="update")
register(watch, "changes", "Show differences since previous updates.", operation="watch", action="changes")


@cli.command()
@click.argument("directory", required=False, type=click.Path(file_okay=False, path_type=Path))
@output
def init(directory: Path | None, project: Path) -> dict:
    """Initialize a project directory."""
    return Project(directory or project).init()


def lifecycle(name: str) -> None:
    @click.option("--apply", is_flag=True, help="Apply the previewed action.")
    @output
    def run(project: Path, apply: bool, check: bool = False) -> dict:
        if name in ("repair", "rebuild", "clean"):
            return maintenance(Project(project), name, apply)
        return package(name, check, apply)

    if name == "update":
        run = click.option("--check", is_flag=True, help="Check the latest version tag on GitHub.")(run)
    cli.command(
        name,
        help={
            "repair": "Restore managed directories and indexes.",
            "rebuild": "Rebuild derived indexes.",
        }.get(name, "Preview or apply " + name + "."),
    )(run)


for command in ("update", "rollback", "uninstall", "repair", "rebuild", "clean"):
    lifecycle(command)


@cli.command()
@click.option("--project", type=click.Path(path_type=Path, file_okay=False), default=Path("."))
@click.option("--online", is_flag=True, help="Allow public queries. Metered providers remain disabled.")
def mcp(project: Path, online: bool) -> None:
    """Serve local MCP tools over stdio."""
    serve(project, online)
