"""Transport-independent operations and small, machine-readable result views."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import cast

from vestigare.citations import verification
from vestigare.config import load_config
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.canonical import canonical
from vestigare.investigations.diagnostics import local_checks
from vestigare.investigations.engine import research, start
from vestigare.investigations.lifecycle import status
from vestigare.investigations.memory import annotate, diff, watch
from vestigare.investigations.planning import BUDGETS, BRANCHES, MODES
from vestigare.investigations.storage import Project
from vestigare.providers.archives import SHADOW
from vestigare.providers.research import PROVIDERS, readiness

EXAMPLES = [
    "vestigare research 'orbital decay' --online --depth quick --json",
    "vestigare discover dataset TESS --provider datacite --online",
    "vestigare research --bibliography references.bib --jsonl",
    "vestigare graph references 10.1000/example",
]
RESEARCH_FIELDS = {
    **{
        k: {"type": "string"}
        for k in ("query", "object_name", "measurement", "bibliography", "model", "vectors", "ads_operator")
    },
    **{
        k: {"type": "integer", "minimum": 0}
        for k in (
            "max_requests",
            "max_candidates",
            "max_full_text",
            "max_storage",
            "provider_limit",
            "year_from",
            "year_to",
            "select",
        )
    },
    **{k: {"type": "number", "minimum": 0} for k in ("max_seconds", "max_cost")},
    **{k: {"type": "array", "items": {"type": "string"}} for k in ("like", "exclude_similar", "source")},
    "providers": {"type": "array", "items": {"enum": list(PROVIDERS)}},
    "disable": {"type": "array", "items": {"enum": list(BRANCHES)}},
    "online": {"type": "boolean"},
    "mineru_fallback": {"type": "boolean"},
    "include_shadow": {"type": "boolean"},
    "kind": {"enum": list(MODES)},
    "depth": {"enum": list(BUDGETS)},
}
FIELDS = {
    "research": (),
    "find": ("query",),
    "verify": (),
    "read": ("identifier",),
    "related": ("identifier",),
    "compare": ("identifier", "other"),
    "gaps": ("run_id",),
    "resume": ("run_id",),
    "continue": ("run_id",),
    "refresh": ("run_id",),
    "export": ("run_id",),
    "diff": ("before", "after"),
    "graph": ("action", "identifier"),
    "runs": (),
    "capabilities": (),
    "doctor": (),
    "examples": (),
    "schema": ("name",),
    "annotate": ("run_id", "identifier", "note"),
    "watch": ("action",),
    "discover": ("kind", "query"),
}


def schema(name: str) -> dict:
    if name not in FIELDS:
        raise ValueError("Unknown operation")
    props: dict[str, object] = {k: {"type": "string"} for k in FIELDS[name]}
    if name in ("research", "find", "discover", "watch"):
        props.update(RESEARCH_FIELDS)
    if name == "find":
        del props["include_shadow"]
    if name == "verify":
        props["identifier"] = {"type": "string", "minLength": 1}
        props["artifact"] = {"type": "string", "minLength": 1}
        props["timeout"] = {"type": "number", "minimum": 0.1, "default": verification.VERIFY_TIMEOUT_SECONDS}
    if name == "graph":
        props["other"] = {"type": "string"}
    if name == "annotate":
        props["reject"] = {"type": "boolean"}
    if name == "export":
        props["format"] = {"enum": ["bibtex", "json", "csv", "markdown"]}
    data: dict[str, object] = {
        "type": "object",
        "properties": props,
        "required": list(FIELDS[name]),
        "additionalProperties": False,
    }
    if name == "research":
        data["anyOf"] = [{"required": [k]} for k in ("query", "bibliography", "like")]
    if name == "verify":
        data["anyOf"] = [{"required": ["identifier"]}, {"required": ["artifact"]}]
    return data


def view(result: dict, detail: str = "standard") -> dict:
    if "summary" not in result or "papers" not in result or detail == "detailed":
        return result
    keys = (
        "schema_version",
        "status",
        "run_id",
        "query",
        "summary",
        "retention",
        "coverage",
        "gaps",
        "next_actions",
        "artifacts",
        "usage",
        "stop_reason",
        "claim_eligible",
        "changes",
    )
    out = {k: result[k] for k in keys if k in result}
    if detail == "standard":
        out["papers"] = [
            {k: v for k, v in p.items() if k not in ("records", "abstract")}
            for p in result["papers"]
            if p["selected"]
        ]
        out["measurements"] = result["measurements"]
        out["disagreements"] = result["disagreements"]
    return out


def inspect_paper(project: Project, identifier: str) -> dict:
    key = canonical(identifier)
    requested = extract_arxiv_id(identifier)
    pinned = requested and re.search(r"v\d+$", requested)
    fallback = None
    for r in project.list_runs():
        if r["status"] not in ("completed", "partial"):
            continue
        run = project.load(r["run_id"])
        for paper in run["papers"]:
            if key in paper["identifiers"] or key == paper["id"]:
                if pinned:
                    versions = {
                        extract_arxiv_id(item["source_url"])
                        for item in paper.get("artifacts", {}).values()
                        if item.get("channel", "").startswith("arxiv-")
                    } or {row.get("arxiv_id") for row in paper["records"]}
                    if requested not in versions:
                        continue
                result = dict(
                    run_id=run["run_id"],
                    paper=paper,
                    evidence=[e for e in run["evidence"] if e["paper"] == paper["id"]],
                    measurements=[m for m in run["measurements"] if m["paper"] == paper["id"]],
                )
                if paper.get("read") or paper.get("artifacts"):
                    result["sources"] = [
                        row
                        for row in json.loads(project.read(run["run_id"], "sources.json"))
                        if row["id"] == paper["id"]
                    ]
                    return result
                if fallback is None or (paper.get("passages") and not fallback["paper"].get("passages")):
                    fallback = result
    if fallback:
        return fallback
    raise LookupError("No retained paper. Run research with a source or public identifier first")


def execute(operation: str, *, project: str | Path = ".", **params: object) -> dict:
    if operation == "verify":
        return verification.verify_paper(**params)
    workspace = Project(project)
    if operation == "capabilities":
        return {
            "schema_version": "1.0",
            "operations": {k: schema(k) for k in FIELDS},
            "budgets": {
                k: dict(zip(("requests", "candidates", "full_text"), v, strict=True))
                for k, v in BUDGETS.items()
            },
            "providers": readiness(),
            "pdf_fallbacks": {
                "include_shadow": list(SHADOW),
                "default": not load_config().get("oa_only", False),
            },
            "formats": ["json", "jsonl", "human"],
            "limitations": [
                "Research network access requires an enabled policy",
                "Metadata cannot establish claims",
                "OpenAlex requires an explicit cost allowance",
                "Read and compare use retained sources",
            ],
            "recovery": "Inspect gaps, then resume an interrupted run or refresh a completed one",
        }
    if operation == "schema":
        return schema(params["name"])
    if operation == "examples":
        return {"examples": EXAMPLES}
    if operation == "doctor":
        return {**status(workspace), **local_checks()}
    if operation == "status":
        return status(workspace)
    if operation in ("research", "find", "discover"):
        if operation == "find":
            params.update(max_full_text=0, disable=list(BRANCHES))
        return research(project=project, **params)
    if operation in ("read", "compare"):
        left = inspect_paper(workspace, params["identifier"])
        if operation == "read":
            return left
        right = inspect_paper(workspace, params["other"])
        return {"left": left, "right": right}
    if operation in ("graph", "related"):
        workspace.init()
        if operation == "related":
            params["action"] = "related"
        return workspace.graph(**params)
    if operation == "runs":
        return {"runs": workspace.list_runs()}
    if operation == "diff":
        return diff(workspace.load(params["before"]), workspace.load(params["after"]))
    if operation == "annotate":
        return annotate(workspace, **params)
    if operation == "watch":
        return watch(workspace, **params)
    run_id = params.get("run_id")
    if operation in ("resume", "continue", "refresh"):
        if operation == "resume" or workspace.manifest(run_id)["status"] == "running":
            return start(workspace, {}, resume_id=run_id, event=params.get("event"))
        previous = workspace.load(run_id)
        plan = previous["plan"]
        if operation == "continue":
            plan["like"] = list(
                dict.fromkeys(
                    plan["like"] + [p["id"] for p in previous["papers"] if p["selected"] and p["doi"]]
                )
            )
        result = start(
            workspace, plan, parent=run_id, refresh=operation == "refresh", event=params.get("event")
        )
        return {**result, "changes": diff(previous, result)}
    if operation == "gaps":
        return view(workspace.load(run_id), "compact")
    if operation == "export":
        fmt = params.get("format", "bibtex")
        name = {
            "json": "papers.json",
            "bibtex": "references.bib",
            "csv": "measurements.csv",
            "markdown": "summary.md",
        }[fmt]
        return {"run_id": run_id, "format": fmt, "content": workspace.read(run_id, name).decode()}
    raise ValueError("Unknown operation")


def serve(project: Path, online: bool = False) -> None:
    """MCP stdio, one JSON-RPC message per line. Restrict tools to the configured project."""
    import sys

    project = project.resolve()
    names = [
        "capabilities",
        "research",
        "find",
        "verify",
        "read",
        "compare",
        "related",
        "runs",
        "diff",
        "gaps",
        "graph",
        "export",
    ]
    tools: dict[str, dict[str, object]] = {}
    for name in names:
        spec = schema(name)
        for field in (
            "bibliography",
            "source",
            "model",
            "vectors",
            "online",
            "max_cost",
            "mineru_fallback",
            "include_shadow",
        ):
            spec["properties"].pop(field, None)
        if "anyOf" in spec:
            spec["anyOf"] = [v for v in spec["anyOf"] if v["required"][0] in spec["properties"]]
        description = f"Vestigare {name}"
        if name == "verify":
            description = "Verify live metadata (requires mcp --online). Artifact paths are relative to the project."
        tools[name] = dict(name=name, description=description, inputSchema=spec)
    for line in sys.stdin:
        message_id = None
        try:
            msg = json.loads(line)
            if "id" not in msg:
                continue
            message_id = msg["id"]
            params = msg.get("params", {})
            method = msg["method"]
            if method == "initialize":
                from vestigare import __version__

                requested = params.get("protocolVersion")
                protocol = (
                    requested
                    if requested in ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
                    else "2025-06-18"
                )
                result = dict(
                    protocolVersion=protocol,
                    capabilities={"tools": {}},
                    serverInfo={"name": "vestigare", "version": __version__},
                )
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(tools.values())}
            elif method == "tools/call":
                name, args = params["name"], params.get("arguments", {})
                if name not in tools or not isinstance(args, dict):
                    raise ValueError("Unknown tool or restricted argument")
                args = cast(dict[str, object], args)
                tool_schema = cast(dict[str, object], tools[name]["inputSchema"])
                properties = cast(dict[str, object], tool_schema["properties"])
                if set(args) - set(properties):
                    raise ValueError("Unknown tool or restricted argument")
                if name in ("research", "find"):
                    args["online"] = online
                if name == "verify":
                    if not online:
                        raise PermissionError("Verification requires mcp --online")
                    if "artifact" in args:
                        artifact: object = args["artifact"]
                        if not isinstance(artifact, str) or not artifact.strip():
                            raise ValueError("Invalid project artifact")
                        relative = Path(artifact)
                        if relative.anchor or not relative.parts or any(p.startswith(".") for p in relative.parts):
                            raise ValueError("Invalid project artifact")
                        path = project / relative
                        if path.resolve() != path:
                            raise ValueError("Invalid project artifact")
                        args["artifact"] = path
                value = view(execute(name, project=project, **args))
                if name == "capabilities":
                    value["operations"] = {k: tools[k]["inputSchema"] for k in names}
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            else:
                raise KeyError("Unsupported method")
            response = {"result": result}
        except Exception as exc:
            response = {
                "error": {
                    "code": -32700 if isinstance(exc, json.JSONDecodeError) else -32602,
                    "message": type(exc).__name__,
                }
            }
        print(json.dumps({"jsonrpc": "2.0", "id": message_id, **response}), flush=True)
