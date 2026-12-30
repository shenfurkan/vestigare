"""Living reviews retain the earlier snapshot and record every update."""

from __future__ import annotations

from uuid import uuid4

from vestigare.investigations.engine import start
from vestigare.investigations.identity import canonical
from vestigare.investigations.planning import make_plan
from vestigare.investigations.storage import Project
from vestigare.requests.storage import read_json, request_lock, write_json


def diff(a: dict, b: dict) -> dict:
    old = {i: p for p in a["papers"] for i in p["identifiers"]}
    changes = {
        "new": [],
        "revised_preprints": [],
        "published_versions": [],
        "new_full_text": [],
        "new_citations": [],
        "corrections": [],
        "retractions": [],
    }
    for p in b["papers"]:
        previous = next((old[i] for i in p["identifiers"] if i in old), None)
        if not previous:
            changes["new"].append(p["id"])
            continue
        if p["read"] and not previous["read"]:
            changes["new_full_text"].append(p["id"])
        if p["doi"] and not previous["doi"]:
            changes["published_versions"].append(p["id"])
        if p["is_retracted"] and not previous["is_retracted"]:
            changes["retractions"].append(p["id"])
        before = {r.get("arxiv_id") for r in previous["records"]}
        if any(r.get("arxiv_id") and r["arxiv_id"] not in before for r in p["records"]):
            changes["revised_preprints"].append(p["id"])
    old_edges = {(e["source"], e["relation"], e["target"]) for e in a["graph"]}
    for e in b["graph"]:
        if (
            e["relation"] in ("corrects", "cites")
            and (e["source"], e["relation"], e["target"]) not in old_edges
        ):
            changes["corrections" if e["relation"] == "corrects" else "new_citations"].append(e)
    return dict(
        before=a["run_id"],
        after=b["run_id"],
        **changes,
        review_conclusions=any(changes.values()) or a["measurements"] != b["measurements"],
    )


def annotate(project: Project, run_id: str, identifier: str, note: str, reject: bool = False) -> dict:
    key = canonical(identifier)
    if not any(key in p["identifiers"] for p in project.load(run_id)["papers"]):
        raise ValueError("Identifier absent from run")
    annotation = dict(run_id=run_id, id=key, note=note, reject=reject)
    with request_lock(project.home):
        config = read_json(project.config)
        config["notes"].append(annotation)
        write_json(project.config, config)
    return annotation


def watch(project: Project, action: str, **options: object) -> dict:
    project.init()
    if action == "add":
        plan = make_plan(**options)
        identifier = "watch_" + uuid4().hex[:12]
        with request_lock(project.home):
            data = read_json(project.config)
            data["watch"][identifier] = {"plan": plan, "runs": []}
            write_json(project.config, data)
        return {"watch_id": identifier, "plan": plan}
    if action not in ("update", "changes"):
        raise ValueError("Unknown watch operation")
    results = {}
    for identifier, entry in read_json(project.config)["watch"].items():
        runs = entry["runs"]
        if action == "update":
            result = start(project, entry["plan"], parent=runs[-1] if runs else None, refresh=True)
            with request_lock(project.home):
                data = read_json(project.config)
                runs = data["watch"][identifier]["runs"]
                runs.append(result["run_id"])
                write_json(project.config, data)
        results[identifier] = {"runs": runs}
        if len(runs) >= 2:
            results[identifier]["changes"] = diff(project.load(runs[-2]), project.load(runs[-1]))
    return {"watches": results}
