"""Bounded research service shared by Click, the Python API and MCP."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import time
from typing import Callable
from uuid import uuid4

from vestigare.investigations import archive
from vestigare.investigations.evidence import dossier, extract, QUANTITIES
from vestigare.investigations.identity import canonical, graph, merge
from vestigare.investigations.ingestion import Ingestion
from vestigare.investigations.planning import expand, initial, make_plan, seed_tasks, task
from vestigare.investigations.retention import Retention
from vestigare.investigations.ranking import rank
from vestigare.investigations.storage import FILES, Project, atomic, digest, encode, safe
from vestigare.providers import research as providers
from vestigare.requests.context import _timestamp
from vestigare.requests.storage import read_json, request_lock, write_json

Event = Callable[[dict], None]


class Investigation(Ingestion):
    def __init__(self, project: Project, state: dict, event: Event | None) -> None:
        self.project = project
        self.state = state
        self.plan = state["plan"]
        self.limits = self.plan["limits"]
        self.usage = state["usage"]
        self.folder = project.path(state["run_id"])
        self.checkpoint = safe(self.folder / "checkpoint.json")
        self.event = event
        self.available = providers.readiness()
        self.last_request: dict[str, float] = {}
        self.deadline = time.monotonic() + self.limits["seconds"] - self.usage["seconds"]

    def save(self) -> None:
        self.usage["seconds"] = round(self.limits["seconds"] - self.deadline + time.monotonic(), 4)
        write_json(self.checkpoint, self.state)

    def gap(self, message: str) -> None:
        if message not in self.state["gaps"]:
            self.state["gaps"].append(message)

    def record(self, action: dict, status: str, **details: object) -> None:
        decision = {**action, "status": status, **details}
        self.state["decisions"].append(decision)
        if self.event:
            self.event({"event": "decision", "run_id": self.state["run_id"], **decision})

    def checks(self, papers: list[dict]) -> list[dict]:
        if not self.plan["online"] or "verification" in self.plan["disable"]:
            return []
        out = []
        for p in papers:
            if not p["selected"]:
                continue
            ids = p["identifiers"]
            arxiv = next((r["arxiv_id"] for r in p["records"] if r.get("arxiv_id")), None)
            bibcode = next((i for i in ids if i.startswith("bibcode:")), None)
            doi = canonical(p["doi"]) if p["doi"] else None
            for name, identity in (("arxiv", arxiv), ("ads", bibcode or doi), ("crossref", doi)):
                if not identity or name not in self.plan["providers"]:
                    continue
                if name == "ads" and arxiv and "arxiv" in self.plan["providers"]:
                    continue
                if any(r["provider"] == name and r.get("verified") for r in p["records"]):
                    continue
                out.extend(seed_tasks({"providers": [name], "disable": ["citations"]}, [identity]))
        return sorted(out, key=lambda action: action["provider"] != "arxiv")

    def contexts(self, papers: list[dict]) -> list[dict]:
        if (
            not self.plan["online"]
            or "reading" in self.plan["disable"]
            or "sciverse" not in self.plan["providers"]
        ):
            return []
        tasks = {}
        for p in papers:
            if not p["selected"]:
                continue
            blocked = {r.get("content_id") for r in p["records"] if r.get("is_content_accessible") is False}
            for r in p["records"]:
                hit = r.get("passage")
                if hit and hit["doc_id"] not in blocked and not hit.get("context"):
                    key = hit["doc_id"], hit["offset"]
                    tasks[key] = task(
                        "sciverse", "read_content", key[0], "Inspect matching passage", offset=key[1]
                    )
        return list(tasks.values())[: self.limits["full_text"]]

    def reserve_reads(self, papers: list[dict]) -> int:
        if "reading" in self.plan["disable"]:
            return 0
        targets = [p for p in papers if p["selected"] and not any(r.get("text") for r in p["records"])]
        count = self.limits["full_text"] - self.usage["full_text"]
        reserve = len(self.contexts(papers))
        for p in targets[:count]:
            routes = archive.routes(p, self.plan)
            if routes:
                reserve += 2 if routes[0][0] == "arxiv" else 1
            elif self.plan.get("include_shadow") and p["doi"]:
                reserve += 2
            elif "core" in self.plan["providers"] or "europe_pmc" in self.plan["providers"]:
                reserve += 1
        return reserve

    def reading(self, papers: list[dict]) -> list[dict]:
        out = []
        for p in papers:
            if not p["selected"] or any(r.get("text") for r in p["records"]):
                continue
            if len(out) >= self.limits["full_text"] - self.usage["full_text"]:
                break
            for r in p["records"]:
                if r.get("pmcid") and r.get("oa") and "europe_pmc" in self.plan["providers"]:
                    out.append(
                        task(
                            "europe_pmc",
                            "read",
                            r["pmcid"],
                            "Inspect open article",
                            ids=p["identifiers"],
                            bound=self.limits["storage"] - self.usage["storage"],
                        )
                    )
                    break
            else:
                if p["doi"] and "core" in self.plan["providers"]:
                    out.append(
                        task("core", "read", f'doi:"{p["doi"]}"', "Try repository text", ids=p["identifiers"])
                    )
        return out

    def run(self) -> dict:
        s, plan = self.state, self.plan
        if s["phase"] == "start":
            self.record(
                task(
                    "planner", "plan", plan["query"], f"{plan['kind']} investigation, {plan['depth']} budget"
                ),
                "completed",
                providers=plan["providers"] if plan["online"] else [],
                object_name=plan["object_name"],
                measurement=plan["measurement"],
            )
            self.local()
            if plan["online"]:
                s["pending"] = initial(plan)
                if not s["pending"]:
                    self.gap(
                        "Selected providers have no applicable action. Supply a matching object or example"
                    )
                if plan["model"] and "terminology" not in plan["disable"]:
                    s["pending"].insert(
                        0,
                        task("model", "model", plan["query"], "Local model suggestions", model=plan["model"]),
                    )
            else:
                self.gap("Remote discovery disabled. Use --online for public queries")
            s["phase"] = "discovery"
            self.save()
        while True:
            self.run_tasks()
            papers = rank(merge(s["rows"]), plan)
            if s["phase"] == "discovery":
                relevant = {p["id"] for p in papers if p["relevant"]}
                previous = set(s["relevant"])
                gain = len(relevant - previous) / max(1, len(previous))
                s["stale"] = s["stale"] + 1 if s["round"] and gain < 0.05 else 0
                s["relevant"] = sorted(relevant)
                s["round"] += 1
                stop = None
                if not plan["online"]:
                    stop = "offline"
                elif self.usage["storage"] >= self.limits["storage"]:
                    stop = "storage budget"
                elif s["stale"] >= 2:
                    stop = "two expansion rounds below 5% new relevant results"
                elif self.usage["candidates"] >= self.limits["candidates"]:
                    stop = "candidate budget"
                elif time.monotonic() >= self.deadline:
                    stop = "time budget"
                elif self.usage["requests"] >= self.limits["requests"]:
                    stop = "request budget"
                else:
                    actions = expand(plan, papers, s)
                    remaining = self.limits["requests"] - self.usage["requests"]
                    reserve = self.reserve_reads(papers) + len(self.checks(papers))
                    if not actions:
                        stop = "no useful discovery actions"
                    elif remaining <= reserve:
                        stop = "reserved requests for verification and reading"
                    else:
                        s["pending"] = actions[: remaining - reserve]
                self.record(
                    task(
                        "planner", "evaluate", "", f"{len(relevant)} relevant, {len(relevant - previous)} new"
                    ),
                    "completed",
                    outcome=stop or "expand",
                    round=s["round"],
                )
                if stop:
                    s["stop"] = stop
                    if "budget" in stop:
                        self.gap(f"Reached {stop}")
                    s["phase"] = "verify"
                    checks = self.checks(papers)
                    remaining = self.limits["requests"] - self.usage["requests"]
                    s["pending"] = checks[: max(1, remaining - self.reserve_reads(papers))]
            elif s["phase"] == "verify":
                s["phase"] = "passages"
                contexts = self.contexts(papers)
                remaining = self.limits["requests"] - self.usage["requests"]
                if any(p["selected"] and archive.routes(p, plan) for p in papers):
                    contexts = contexts[: max(1, remaining - 2)]
                s["pending"] = contexts
            elif s["phase"] == "passages":
                if "reading" not in plan["disable"] and self.limits["full_text"]:
                    Retention(self).collect(papers)
                    if plan["online"]:
                        s["pending"] = self.reading(papers)
                s["phase"] = "read"
            elif (
                s["phase"] == "read"
                and plan["online"]
                and "reading" not in plan["disable"]
                and "core" in plan["providers"]
            ):
                s["phase"] = "fallback"
                s["pending"] = [
                    task("core", "read", f'doi:"{p["doi"]}"', "Try repository text", ids=p["identifiers"])
                    for p in papers
                    if p["selected"] and p["doi"] and not any(r.get("text") for r in p["records"])
                ]
            else:
                break
            self.save()
        return self.finish(papers)

    def finish(self, papers: list[dict]) -> dict:
        s = self.state
        run = s["run_id"]
        for p in papers:
            p["artifacts"] = {k: v for r in p["records"] for k, v in r.get("artifacts", {}).items()}
            p["source_urls"] = list(
                dict.fromkeys(
                    r["url"]
                    for r in p["records"]
                    if isinstance(r.get("url"), str) and r["url"].startswith("https://")
                )
            )
            p["passages"] = len(
                {
                    (hit["doc_id"], hit["offset"])
                    for r in p["records"]
                    if (hit := r.get("passage")) and hit.get("context")
                }
            )
        documents = [
            {"id": p["id"], "source": r.get("location", r["provider"]), "text": r["text"]}
            for p in papers
            for r in p["records"]
            if r.get("text")
        ]
        evidence, measurements, differences = extract(papers, self.plan)
        selected = [p for p in papers if p["selected"]]
        inspected = sum(p["read"] for p in selected)
        verified = sum(p["verified"] for p in selected)
        if not selected:
            self.gap("No relevant papers selected. Try additional sources or identifiers")
        if len(selected) > inspected:
            self.gap(f"{len(selected) - inspected} selected works lack inspected full text")
        if len(selected) > verified:
            self.gap(f"{len(selected) - verified} selected identities remain unverified")
        if differences:
            self.gap("Measurement differences require comparison of definitions and assumptions")
        requested = (self.plan["measurement"] or "").lower()
        if requested and not any(
            m["kind"] != "abstract_lead"
            and m["quantity"].lower() in [requested, *QUANTITIES.get(requested, [])]
            for m in measurements
        ):
            self.gap("Requested measurement not located in inspected material")
        coverage = {}
        for d in s["decisions"]:
            for key in (d["provider"], d["op"]):
                status = d["status"]
                coverage[key] = status if coverage.get(key, status) == status else "partial"
        edges = graph(papers, evidence, measurements)
        shared = Counter(
            dst for _, dst in {(e["source"], e["target"]) for e in edges if e["relation"] == "cites"}
        )
        for alias in s["aliases"]:
            edges.append(
                dict(
                    source=f"object:{self.plan['object_name']}",
                    relation="alias",
                    target=f"object:{alias}",
                    origin="simbad",
                    verified=True,
                    confidence=1.0,
                )
            )
        for label, ops in {
            "keyword_search": ("search",),
            "citation_search": ("citations", "references"),
            "object_bibliography": ("simbad", "exoplanet", "spectra", "vizier"),
            "dataset_search": ("datacite", "openaire", "zenodo", "dryad", "figshare"),
            "full_text": ("read",),
        }.items():
            statuses = {coverage[op] for op in ops if op in coverage}
            coverage[label] = (
                next(iter(statuses)) if len(statuses) == 1 else "partial" if statuses else "not_attempted"
            )
        if inspected:
            coverage["full_text"] = "completed" if inspected == len(selected) else "partial"
        result = dict(
            schema_version="1.0",
            run_id=run,
            query=self.plan["query"],
            plan=self.plan,
            created_at=s["created_at"],
            parent=s["parent"],
            status="partial" if s["gaps"] else "completed",
            claim_eligible=False,
            summary=dict(
                papers_discovered=len(papers),
                papers_selected=len(selected),
                papers_verified=verified,
                papers_read=inspected,
            ),
            retention=dict(
                contexts_read=sum(p["passages"] for p in selected),
                pdfs_retained=sum("pdf" in p["artifacts"] for p in selected),
                original_sources=sum("original" in p["artifacts"] for p in selected),
                reconstructions=sum("mineru" in p["artifacts"] for p in selected),
            ),
            coverage=coverage,
            gaps=s["gaps"],
            next_actions=[
                {
                    "action": "inspect_sources" if "measurement" in g.lower() or "text" in g else "refresh",
                    "reason": g,
                }
                for g in s["gaps"]
            ],
            decisions=s["decisions"],
            papers=papers,
            evidence=evidence,
            measurements=measurements,
            disagreements=differences,
            graph=edges,
            aliases=s["aliases"],
            terminology=s["terms"],
            shared_references={k: v for k, v in shared.items() if v > 1},
            usage=self.usage,
            stop_reason=s["stop"],
            annotations=s["annotations"],
            artifacts={
                "directory": str(self.folder),
                "literature": str(self.project.literature),
                "manifest": "manifest.json",
                **{Path(f).stem: f for f in sorted(FILES)},
            },
        )
        data = dossier(result)
        data["sources.json"] = encode(documents)
        for name, content in data.items():
            atomic(safe(self.folder / name), content)
        self.project.index_result(result)
        info = self.project.manifest(run)
        info.update(status=result["status"], cache=s["done"], files={n: digest(v) for n, v in data.items()})
        write_json(self.folder / "manifest.json", info)
        self.checkpoint.unlink(missing_ok=True)
        return result


def start(
    project: Project,
    plan: dict,
    *,
    parent: str | None = None,
    refresh: bool = False,
    event: Event | None = None,
    resume_id: str | None = None,
) -> dict:
    project.init()
    with request_lock(project.home):
        if resume_id:
            if project.manifest(resume_id)["status"] != "running":
                return project.load(resume_id)
            state = read_json(safe(project.path(resume_id) / "checkpoint.json"))
            if state.get("run_id") != resume_id:
                raise ValueError("Checkpoint mismatch")
        else:
            run = "research_" + uuid4().hex[:16]
            folder = project.path(run)
            folder.mkdir(mode=0o700)
            config = read_json(project.config)
            notes = project.load(parent)["annotations"] if parent else []
            notes += [n for n in config["notes"] if n["run_id"] == parent]
            for n in notes:
                if n["reject"] and n["id"] not in plan["exclude_similar"]:
                    plan["exclude_similar"].append(n["id"])
            info = dict(
                schema_version="1.0",
                owner=config["owner"],
                run_id=run,
                query=plan["query"],
                status="running",
                created_at=_timestamp(),
            )
            state = dict(
                **info,
                plan=plan,
                parent=parent,
                refresh=refresh,
                rows=[],
                pending=[],
                done=[],
                groups=[],
                failed=[],
                more=[],
                annotations=notes,
                gaps=[],
                decisions=[],
                aliases=[],
                terms=[],
                phase="start",
                round=0,
                stale=0,
                relevant=[],
                usage=dict(requests=0, candidates=0, full_text=0, cost=0, seconds=0, storage=0, providers={}),
            )
            write_json(folder / "checkpoint.json", state)
            write_json(folder / "manifest.json", info)
        if event:
            event({"event": "started", "run_id": state["run_id"]})
        return Investigation(project, state, event).run()


def research(
    query: str = "", *, project: str | Path = ".", event: Event | None = None, **options: object
) -> dict:
    """Run one research plan. Network access uses the saved policy unless explicitly overridden."""
    return start(Project(project), make_plan(query, **options), event=event)
