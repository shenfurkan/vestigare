"""Budgeted artifact acquisition and resumption for a selected set of papers."""

from __future__ import annotations

from pathlib import Path
import time
from typing import TYPE_CHECKING

from vestigare.conversion import api as mineru
from vestigare.identifiers.arxiv import extract_arxiv_id
from vestigare.investigations import archive
from vestigare.investigations.planning import task
from vestigare.investigations.storage import digest, safe
from vestigare.providers import research as providers
from vestigare.providers import archives, solver

if TYPE_CHECKING:
    from vestigare.investigations.engine import Investigation


class BudgetExceeded(Exception):
    pass


class Retention:
    def __init__(self, run: Investigation) -> None:
        self.run = run
        self.steps = run.state.setdefault("archive_steps", {})
        self.batches = run.state.setdefault("batches", {})
        self.no_source = run.state.setdefault("no_source", [])

    def reserve(self, provider: str) -> float:
        run = self.run
        usage, limits = run.usage, run.limits
        allowed = provider in run.plan["providers"]
        if provider == "mineru":
            allowed = run.plan.get("mineru_fallback")
        elif provider in archives.SHADOW:
            allowed = run.plan.get("include_shadow")
        if not run.plan["online"] or not allowed:
            raise ValueError("Operation violates network policy")
        if usage["requests"] >= limits["requests"]:
            raise BudgetExceeded("Request limit reached")
        if usage["providers"].get(provider, 0) >= limits["provider"]:
            raise BudgetExceeded(f"{provider} request limit reached")
        delay = run.last_request.get(provider, 0) + (3.1 if provider == "arxiv" else 0.5) - time.monotonic()
        if time.monotonic() + max(0, delay) >= run.deadline:
            raise BudgetExceeded("Time limit reached")
        if delay > 0:
            time.sleep(delay)
        usage["requests"] += 1
        usage["providers"][provider] = usage["providers"].get(provider, 0) + 1
        run.last_request[provider] = time.monotonic()
        run.save()
        return min(60, max(0.01, run.deadline - time.monotonic()))

    def convert(self, root: Path, pdf: Path, checksum: str, bound: int) -> None:
        run = self.run
        remaining = min(
            run.limits["requests"] - run.usage["requests"],
            run.limits["provider"] - run.usage["providers"].get("mineru", 0),
        )
        if remaining < (2 if checksum in self.batches else 4):
            raise BudgetExceeded("Insufficient request budget for MinerU")

        def uploaded(batch: str) -> None:
            self.batches[checksum] = batch
            run.save()

        mineru.convert_pdf_to_latex(
            pdf,
            output_dir=root,
            enable_table=True,
            enable_formula=True,
            is_ocr=not (pdf.parent / "paper.txt").exists(),
            before_request=lambda: self.reserve("mineru"),
            on_uploaded=uploaded,
            resume_batch=self.batches.get(checksum),
            max_bytes=bound,
        )

    def obtain(
        self, paper: dict, base: Path, provider: str, kind: str, url: str, archive_key: str | None = None
    ) -> dict | None:
        run = self.run
        directory = base / kind
        op = {"pdf": "download_pdf", "original": "original_tex", "mineru": "reconstruct_tex"}[kind]
        action = task(provider, op, paper["id"], "Retain selected source for offline reading")
        step = str(directory)
        if step in self.steps and not self.steps[step]:
            return None
        cached = directory.exists()
        prior = None
        if provider == "arxiv":
            prior = run.state.get("prior_downloads", {}).get(extract_arxiv_id(url), {}).get(kind)
        if (
            not cached
            and not prior
            and (not run.plan["online"] or (provider == "mineru" and not run.plan.get("mineru_fallback")))
        ):
            return None
        bound = run.limits["storage"] - run.usage["storage"]
        details = {}
        artifact = None
        try:
            safe(base)
            safe(directory)
            if cached:
                data = archive.verify(directory)
                if data["source_url"] != url:
                    raise ValueError("Source mismatch")
            elif bound <= 0:
                raise BudgetExceeded("Storage limit reached")
            elif kind == "mineru":
                pdf = safe(safe(base / "pdf") / "paper.pdf")
                sha = digest(pdf.read_bytes())
                data = archive.publish(
                    directory,
                    paper,
                    "mineru-reconstruction",
                    url,
                    bound,
                    lambda root: self.convert(root, pdf, sha, bound),
                    pdf_sha256=sha,
                )
            else:
                extra = {}
                if prior:
                    retained = Path(prior)
                    relative = retained.relative_to(run.project.literature)
                    if ".." in relative.parts or retained.resolve() != retained or not retained.is_file():
                        raise ValueError("Unsafe retained file path")
                    if retained.stat().st_size > bound:
                        raise BudgetExceeded("Storage limit reached")
                    raw = retained.read_bytes()
                elif provider in archives.SHADOW:

                    def download(target: str) -> bytes:
                        if (
                            provider == "scihub"
                            and target == url
                            and (solver.configured() or solver.service_url())
                        ):
                            return solver.render(target, self.reserve(provider), bound)
                        return providers.request(target, {}, self.reserve(provider), raw=True, bound=bound)

                    raw = archives.pdf(provider, paper["doi"], download)
                    extra["doi_check"] = archives.check_doi(raw, paper["doi"])
                else:
                    raw = providers.request(url, {}, self.reserve(provider), raw=True, bound=bound)
                store = archive.store_pdf if kind == "pdf" else archive.unpack
                data = archive.publish(
                    directory,
                    paper,
                    f"{provider}-{kind}",
                    url,
                    bound,
                    lambda root: store(raw, root, bound),
                    imported_from=prior,
                    archive_key=archive_key,
                    **extra,
                )
            artifact = archive.describe(directory, data)
            if step in self.steps:
                return artifact
            if not cached:
                run.usage["storage"] += data["size"] + (directory / "provenance.json").stat().st_size
            status = "completed"
            details = dict(cached=cached, imported=bool(prior and not cached), receipt=artifact["receipt"])
        except BudgetExceeded as error:
            run.gap(str(error))
            status, details = "skipped", dict(code="budget", recovery=str(error))
        except Exception as error:
            # URLs returned by upload services and exception messages may contain credentials.
            code = getattr(getattr(error, "response", None), "status_code", None)
            if (
                kind == "original"
                and not cached
                and (code in (404, 410) or isinstance(error, archive.NoOriginalSource))
            ):
                self.no_source.append(str(base))
                status, details = "unavailable", dict(code="no_author_tex", http_status=code)
                run.gap(f"{paper['id']} has no available author TeX")
            else:
                status, details = "failed", dict(code=type(error).__name__, http_status=code)
                run.gap(f"{paper['id']} {op} failed. Check retained files, provider access and storage")
        self.steps[step] = status == "completed"
        run.record(action, status, **details)
        run.save()
        return artifact

    def collect(self, papers: list[dict]) -> None:
        run = self.run
        targets = run.state.setdefault(
            "targets",
            [
                p["id"]
                for p in papers
                if p["selected"]
                and not any(r.get("text") for r in p["records"])
                and archive.routes(p, run.plan)
            ][: run.limits["full_text"] - run.usage["full_text"]],
        )
        for paper in papers:
            if paper["id"] not in targets or any(r.get("artifacts") for r in paper["records"]):
                continue
            if time.monotonic() >= run.deadline:
                run.gap("Time limit reached")
                break
            artifacts = {}
            routes = archive.routes(paper, run.plan)

            # A retained second-choice copy must not retrigger the unsuccessful first lookup.
            def priority(route: tuple[str, str, str]) -> int:
                provider, key, _ = route
                if provider not in archives.SHADOW:
                    return 0
                try:
                    return 1 if (archive.folder(run.project, provider, key) / "pdf").is_dir() else 2
                except ValueError:
                    return 2

            for provider, key, url in sorted(routes, key=priority):
                try:
                    base = archive.folder(run.project, provider, key)
                except ValueError:
                    run.gap(f"{paper['id']} archive path is unsafe")
                    continue
                pdf = self.obtain(paper, base, provider, "pdf", url, key)
                if pdf:
                    artifacts["pdf"] = pdf
                if provider == "arxiv" and (not (base / "mineru").exists() or (base / "original").exists()):
                    source = self.obtain(paper, base, provider, "original", url.replace("/pdf/", "/src/"))
                    if source:
                        artifacts["original"] = source
                if pdf:
                    absent = provider != "arxiv" or str(base) in self.no_source
                    can_convert = absent and paper["verified"] and not pdf.get("imported_from")
                    if (
                        provider not in archives.SHADOW
                        and "original" not in artifacts
                        and (can_convert or (base / "mineru").exists())
                    ):
                        rebuilt = self.obtain(paper, base, "mineru", "mineru", url)
                        if rebuilt:
                            artifacts["mineru"] = rebuilt
                    break
            if not artifacts:
                continue
            main = artifacts.get("original") or artifacts["pdf"]
            origin = main["channel"].split("-", 1)[0]
            row = next((r for r in paper["records"] if r["provider"] == origin), paper["records"][0])
            row["artifacts"] = artifacts
            for kind in ("original", "mineru", "pdf"):
                if kind not in artifacts:
                    continue
                remaining = run.limits["storage"] - run.usage["storage"]
                content = archive.text_source(artifacts[kind], remaining)
                if content:
                    location, body = content
                    if len(body.encode()) <= remaining:
                        row.update(location=location, text=body, text_origin=kind)
                        run.usage["storage"] += len(body.encode())
                        run.usage["full_text"] += 1
                        break
            run.save()
