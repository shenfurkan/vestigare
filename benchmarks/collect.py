"""Explicit public benchmark collection. No client configuration or credentials."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

from vestigare.providers.catalogs import search_arxiv, search_crossref, normalise_source_record

ROOT = Path(__file__).parent


def collect(provider: str) -> None:
    target = ROOT / f"{provider}.jsonl"
    queries = json.loads((ROOT / "questions.json").read_text(encoding="utf8"))
    existing = {}
    if target.exists():
        for line in target.read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            if not row["error"]:
                existing[row["query"]] = row
    with target.open("w", encoding="utf8") as stream:
        for item in queries:
            start = time.monotonic()
            query = item["query"]
            if query in existing:
                stream.write(json.dumps(existing[query], ensure_ascii=False) + "\n")
                continue
            rows = []
            error = None
            try:
                if provider == "arxiv":
                    data = search_arxiv(query, 20, 15)["docs"]
                else:
                    data = search_crossref(query, 20, 15, start=0, year_from=None, year_to=None)["results"]
                for raw in data:
                    row = normalise_source_record(provider, raw)
                    rows.append([row["doi"], row["arxiv_id"], row["title"], row["year"]])
            except Exception as exc:
                error = str(getattr(exc, "code", type(exc).__name__))
            stream.write(
                json.dumps(
                    {
                        "query": query,
                        "rows": rows,
                        "error": error,
                        "ms": round(1000 * (time.monotonic() - start)),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            stream.flush()
            if error in ("400", "401", "403", "429"):
                raise RuntimeError(f"{provider} HTTP {error}")
            time.sleep(3.2 if provider == "arxiv" else 1)


if __name__ == "__main__":
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(collect, ["arxiv", "crossref"]))
