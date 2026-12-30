"""Ingestion and bounded task execution for one investigation run."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import time

from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.identifiers.doi import DOI_PATTERN
from vestigare.investigations import archive
from vestigare.providers import research as providers
from vestigare.investigations.evidence import bibliography, local_rows
from vestigare.investigations.identity import canonical, identifiers
from vestigare.investigations.planning import task
from vestigare.investigations.storage import digest, encode, safe
from vestigare.requests.context import _scopes, _timestamp

DAY = 86400


def normalize(row: dict, name: str, position: int) -> dict:
    record = {
        **row,
        "provider": name,
        "provider_rank": position,
        "claim_eligible": False,
        "is_retracted": row.get("is_retracted") if type(row.get("is_retracted")) is bool else None,
    }
    for key in ("verified", "artifacts", "text_origin"):
        record.pop(key, None)
    if name != "sciverse":
        record.pop("passage", None)
    if row.get("doi"):
        value = canonical(row["doi"])
        record["doi"] = value[4:] if value.startswith("doi:") and DOI_PATTERN.fullmatch(value[4:]) else None
    if row.get("arxiv_id"):
        record["arxiv_id"] = extract_arxiv_id(str(row["arxiv_id"]))
    for field in ("venue", "object", "software", "dataset", "method", "instrument", "bibcode"):
        if row.get(field) is not None and not isinstance(row[field], str):
            raise ValueError("Invalid entity metadata")
    if name == "local":
        for field in ("measurements", "links"):
            if not isinstance(record.get(field, []), list):
                raise ValueError("Invalid local relationships")
        if any(
            not isinstance(m, dict) or not {"quantity", "value", "source", "location", "unit"} <= m.keys()
            for m in record.get("measurements", [])
        ):
            raise ValueError("Invalid local measurement")
    record["year"] = providers.year(row.get("year"))
    if isinstance(row.get("authors"), str):
        record["authors"] = row["authors"].split(";")
    if not all(isinstance(v, str) for v in record.get("authors") or []):
        raise ValueError("Invalid author list")
    for field in ("title", "text", "abstract", "location", "publication_type"):
        if record.get(field) is not None and not isinstance(record[field], str):
            raise ValueError("Invalid metadata")
    for edge in row.get("links", []):
        if not isinstance(edge["target"], str) or not isinstance(edge["relation"], str):
            raise ValueError("Invalid link")
        if name in ("local", "bibliography"):
            edge["verified"] = False
    if not any(
        record.get(k)
        for k in (
            "title",
            "doi",
            "arxiv_id",
            "bibcode",
            "pmid",
            "pmcid",
            "provider_id",
            "openalex",
            "ascl",
            "text",
        )
    ):
        raise ValueError("Missing item identity")
    return record


def _retrieve(action: dict, timeout: float, limit: int, key: str | None) -> tuple[list, dict]:
    start = time.monotonic()
    name = action["provider"]
    try:
        if name == "model":
            import httpx

            response = httpx.post(
                "http://127.0.0.1:11434/api/generate",
                json={
                    "model": action["model"],
                    "stream": False,
                    "format": "json",
                    "prompt": 'Suggest up to three scientific search synonyms. Return {"terms":["..."]} for '
                    + action["query"],
                },
                timeout=timeout,
                trust_env=False,
            )

            rows = [{"term": str(s)[:120]} for s in json.loads(response.json()["response"])["terms"][:3]]
        else:
            rows = providers.fetch(action, timeout, limit, key)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("Invalid records")
        if action["op"] not in ("aliases", "model", "read_content"):
            rows = [normalize(r, name, i) for i, r in enumerate(rows, 1)]
        encode(rows)
        status = {"status": "completed"}
    except Exception as error:
        # Network exception messages can contain authentication parameters.
        rows = []
        code = getattr(getattr(error, "response", None), "status_code", None)
        status = {
            "status": "failed",
            "code": type(error).__name__,
            "http_status": code,
            "recovery": "Check provider access and quota, then refresh",
        }
    return rows, {**status, "latency_ms": round((time.monotonic() - start) * 1000)}


class Ingestion:
    def ingest(self, action: dict, rows: list) -> None:
        state = self.state
        name, op = action["provider"], action["op"]
        for r in rows:
            if op == "read_content":
                for hit in state["rows"]:
                    passage = hit.get("passage", {})
                    if passage.get("doc_id") == action["query"] and passage.get("offset") == action["offset"]:
                        size = len(encode(r))
                        if self.usage["storage"] + size > self.limits["storage"]:
                            self.gap("Storage limit reached")
                            break
                        self.usage["storage"] += size
                        passage.update(r)
                continue
            if op == "aliases":
                if r.get("id"):
                    state["aliases"].append(r["id"])
                continue
            if op == "model":
                state["terms"].append(
                    {
                        "parent": self.plan["query"],
                        "origin": "local model",
                        "term": r["term"],
                        "confidence": 0.3,
                    }
                )
                continue
            ids = identifiers(r)
            exact = action.get("identifier") or (action["query"] if op == "lookup" else None)
            if exact:
                pinned = name == "arxiv" and re.search(r"v\d+$", exact)
                if canonical(exact) not in ids or (pinned and extract_arxiv_id(exact) != r.get("arxiv_id")):
                    self.gap(f"{name} returned a conflicting identity for {exact}")
                    continue
                r["verified"] = True
            if op == "read" and (not r.get("text") or not set(ids).intersection(action["ids"])):
                continue
            if action.get("seed"):
                r.setdefault("links", []).append(providers.link("cites", action["seed"], op == "references"))
            if self.plan["kind"] == "software" and self.plan["query"].lower() in (
                "batman",
                "rebound",
                "emcee",
            ):
                text = " ".join(str(r.get(k) or "") for k in ("title", "abstract", "software", "ascl"))
                if (
                    not r.get("ascl")
                    and not re.search(
                        r"transit|astronom|astrophys|orbital|N-body|exoplanet|MCMC|Monte Carlo|planet",
                        text,
                        re.IGNORECASE,
                    )
                    and op not in ("read", "lookup")
                ):
                    continue
            if self.plan["year_from"] or self.plan["year_to"]:
                y = r.get("year")
                if op != "read" and (
                    not y or not (self.plan["year_from"] or 1) <= y <= (self.plan["year_to"] or 9999)
                ):
                    continue
            matches = [
                item
                for item in state["groups"]
                if set(ids).intersection(item)
                and not any(
                    a != b and not a.startswith("sciverse:") and a.partition(":")[0] == b.partition(":")[0]
                    for a in ids
                    for b in item
                )
            ]
            known = len(matches) == 1
            if not known and self.usage["candidates"] >= self.limits["candidates"]:
                self.gap("Candidate limit reached")
                continue
            if r.get("text") and ("reading" in self.plan["disable"] or not r["text"].strip()):
                r.pop("text")
            if r.get("text"):
                if self.usage["full_text"] >= self.limits["full_text"]:
                    r.pop("text")
            size = len(encode(r))
            if self.usage["storage"] + size > self.limits["storage"]:
                self.gap("Storage limit reached")
                continue
            self.usage["storage"] += size
            if r.get("text"):
                self.usage["full_text"] += 1
            if not known:
                self.usage["candidates"] += 1
                state["groups"].append(ids)
            else:
                matches[0].extend(i for i in ids if i not in matches[0])
            state["rows"].append(r)

    def local(self) -> None:
        plan = self.plan
        paths = [Path(p) for p in plan["source"]]
        legacy = safe(self.project.home / "library")
        paths.extend(
            p
            for directory in (self.project.library, legacy)
            if directory.is_dir()
            for p in sorted(directory.iterdir())
            if p.is_file()
            and not p.is_symlink()
            and p.suffix.lower() in {".bib", ".pdf", ".txt", ".md", ".tex", ".json", ".jsonl", ".csv", ".xml"}
        )
        if plan["bibliography"]:
            paths.insert(0, Path(plan["bibliography"]))
        for path in dict.fromkeys(paths):
            if time.monotonic() >= self.deadline:
                self.gap("Time limit reached")
                break
            name = "bibliography" if str(path) == plan["bibliography"] else "local"
            action = task(name, "import", path.name, "Read retained source")
            try:
                if path.suffix.lower() == ".pdf" and (
                    "reading" in plan["disable"] or not self.limits["full_text"]
                ):
                    continue
                if path.stat().st_size > self.limits["storage"] - self.usage["storage"]:
                    self.gap("Storage limit reached")
                    continue
                rows = bibliography(path) if name == "bibliography" else local_rows(path)
                rows = [normalize({**r, "location": str(path)}, name, i) for i, r in enumerate(rows, 1)]
                if name == "bibliography":
                    for row in rows:
                        key = identifiers(row)[0]
                        if key.startswith(("doi:", "bibcode:", "arxiv:")):
                            if key in plan["like"]:
                                self.gap(f"Possible bibliography duplicate {key}")
                            else:
                                plan["like"].append(key)
                        else:
                            self.gap("Bibliography contains unresolved entries")
                self.ingest(action, rows)
                self.record(action, "completed", count=len(rows))
            except Exception as exc:  # A single malformed PDF must not stop the other imports.
                self.gap(f"Unreadable local source {path.name}")
                self.record(action, "failed", code=type(exc).__name__)

        if "reading" not in plan["disable"] and self.limits["full_text"]:
            for row, kind, path in archive.prior_downloads(self.project):
                if time.monotonic() >= self.deadline:
                    break
                self.state.setdefault("prior_downloads", {}).setdefault(row["arxiv_id"], {})[kind] = str(path)
                if not plan["online"]:
                    self.ingest(
                        task("archive", "import", "", "Prior arXiv download"), [normalize(row, "archive", 1)]
                    )
        if not plan["online"]:
            action = task("archive", "import", "", "Find retained papers and passages")
            try:
                for row in archive.inventory(self.project):
                    if time.monotonic() >= self.deadline:
                        break
                    retained = normalize(row, "archive", 1)
                    retained["verified"] = row.get("verified") is True
                    self.ingest(action, [retained])
            except (ValueError, OSError, RuntimeError):
                self.gap("Unable to read a retained paper receipt")
            if "reading" not in plan["disable"] and self.limits["full_text"]:
                for info in self.project.list_runs():
                    if info["status"] not in ("completed", "partial") or time.monotonic() >= self.deadline:
                        continue
                    if info["query"] != plan["query"]:
                        continue
                    previous = self.project.load(info["run_id"])
                    found = False
                    for paper in previous["papers"]:
                        for row in paper["records"]:
                            if row.get("passage"):
                                self.ingest(action, [normalize(row, "sciverse", 1)])
                                found = True
                    if found:
                        break

    def run_tasks(self) -> None:
        state = self.state
        pending = state["pending"]
        limits, usage = self.limits, self.usage
        while pending:
            batch = []
            active = set()
            for a in pending[:]:
                name, op = a["provider"], a["op"]
                family = providers.FAMILIES.get(name, name)
                if family in active or (op == "read" and any(b[0]["op"] == "read" for b in batch)):
                    continue
                if name != "model" and (not self.plan["online"] or name not in self.plan["providers"]):
                    raise ValueError("Operation violates network policy")
                limit = min(25, max(1, limits["candidates"]))
                key = providers.token(name) if name != "model" else None
                scope = _scopes({family: key})[family] if family in ("sciverse", "ads") else key
                identity = digest(
                    encode(
                        [
                            {k: v for k, v in a.items() if k != "reason"},
                            scope,
                            2000 if op == "read_content" else limit,
                        ]
                    )
                )
                if identity in state["done"]:
                    pending.remove(a)
                    continue
                cost = providers.PRICES.get(name, 0)
                issue = None
                if time.monotonic() >= self.deadline:
                    issue = "Time limit reached"
                elif not self.available.get(name, {"available": True})["available"]:
                    issue = f"{name} unavailable. Check credentials and optional dependencies"
                elif name in state["failed"]:
                    issue = f"{name} unavailable for this round"
                elif usage["storage"] >= limits["storage"]:
                    issue = "Storage limit reached"
                elif op == "read" and usage["full_text"] >= limits["full_text"]:
                    pending.remove(a)
                    continue
                ttl = DAY * (
                    7
                    if op in ("references", "citations", "resolve") or (op == "lookup" and name == "datacite")
                    else 1
                )
                cached = None
                if not issue and op == "read_content":
                    try:
                        cached = self.project.passage(identity)
                    except (ValueError, RuntimeError, OSError):
                        issue = "Cannot verify the retained Sciverse passage"
                elif not issue and not state["refresh"] and op not in ("model", "read"):
                    cached = self.project.cached(identity, ttl)
                spacing = {
                    "arxiv": 3.1,
                    "semantic_scholar": 1.05,
                    "openalex": 1.05,
                    "opencitations": 0.35,
                    "datacite": 0.65,
                    "openaire": 2.1,
                    "crossref": 0.2,
                    "dblp": 1.1,
                    "oai": 3.1,
                    "annas_archive": 3.1,
                    "zenodo": 1.1,
                    "hal": 1.1,
                    "dryad": 1.1,
                }.get(family, 0.5)
                delay = self.last_request.get(family, 0) + spacing - time.monotonic()
                if not issue and cached is None and time.monotonic() + max(delay, 0) >= self.deadline:
                    issue = "Time limit reached"
                if not issue and cached is None:
                    if usage["requests"] >= limits["requests"]:
                        issue = "Request limit reached"
                    elif usage["providers"].get(name, 0) >= limits["provider"]:
                        issue = f"{name} request limit reached"
                    elif round(usage["cost"] + cost, 9) > limits["cost"]:
                        issue = f"{name} requires a larger explicit cost budget"
                if issue:
                    self.gap(issue)
                    self.record(
                        a,
                        "skipped",
                        code="unavailable" if "unavailable" in issue else "budget",
                        recovery=issue,
                    )
                    pending.remove(a)
                    continue
                if cached is None:
                    if delay > 0:
                        time.sleep(delay)
                    self.last_request[family] = time.monotonic()
                    usage["requests"] += 1
                    usage["providers"][name] = usage["providers"].get(name, 0) + 1
                    usage["cost"] = round(usage["cost"] + cost, 9)
                batch.append((a, identity, key, cached, limit))
                active.add(family)
                if len(batch) == 6:
                    break
            # Charge in-flight operations before dispatch, including interrupted ones.
            self.save()
            if not batch:
                continue
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = [
                    pool.submit(
                        _retrieve, a, min(25, max(0.01, self.deadline - time.monotonic())), limit, key
                    )
                    if cached is None
                    else None
                    for a, _, key, cached, limit in batch
                ]
                for (a, identity, _, cached, limit), future in zip(batch, futures, strict=True):
                    name = a["provider"]
                    rows, status = (
                        future.result() if future else (cached, {"status": "completed", "latency_ms": 0})
                    )
                    if status["status"] == "completed":
                        if len(rows) >= limit and a["op"] == "search" and name not in state["more"]:
                            state["more"].append(name)
                        if (
                            future
                            and a["op"] not in ("read", "model")
                            and len(encode(rows)) <= limits["storage"] - usage["storage"]
                        ):
                            if a["op"] == "read_content":
                                self.project.passage(identity, rows)
                            else:
                                self.project.cache(identity, rows)
                        if a["op"] == "read_content":
                            rows = [
                                {**row, "file": str(self.project.passages / f"{identity}.json")}
                                for row in rows
                            ]
                        self.ingest(a, rows)
                    else:
                        self.gap(f"{name} {a['op']} failed. Check access and refresh")
                        if status.get("http_status") == 429:
                            state["failed"].extend(
                                peer
                                for peer in self.available
                                if providers.FAMILIES.get(peer, peer) == providers.FAMILIES.get(name, name)
                            )
                        elif status.get("http_status") != 404 and a["op"] not in (
                            "semantic_search",
                            "read_content",
                        ):
                            state["failed"].append(name)
                    pending.remove(a)
                    state["done"].append(identity)
                    self.record(
                        a,
                        **status,
                        count=len(rows),
                        cached=cached is not None,
                        retrieved_at=_timestamp(),
                        cost=providers.PRICES.get(name, 0) if future else 0,
                    )
                    self.save()
