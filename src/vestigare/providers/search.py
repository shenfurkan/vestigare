"""Federated provider search calls shared with the provider registry."""

from __future__ import annotations

import asyncio

import vestigare.providers.ads as ads
from vestigare.providers.catalogs import (
    SEMANTIC_SCHOLAR_SEARCH_LIMIT,
    arxiv_query,
    search_arxiv,
    search_crossref,
    search_openalex,
    search_semantic_scholar,
)
from vestigare.providers.profile import build_ads_query
from vestigare.providers.sciverse import call_sciverse, call_with_retry, sciverse_result_count


def _search_provider(name: str, request: dict, credential: str | None, timeout: float) -> dict:
    query, limit = request["query"], request["limit"]
    page = request.get("page", 1)
    start = (page - 1) * limit
    years = {key: request[key] for key in ("year_from", "year_to") if request[key] is not None}
    if name == "ads":
        ads_query = build_ads_query(query, request.get("venues", ()))
        if years:
            ads_query = f"({ads_query}) year:{years.get('year_from', '*')}-{years.get('year_to', '*')}"
        response = ads.search_ads(
            ads_query, sort="relevance", rows=limit, start=start, token=credential, timeout=timeout
        )
        return {
            "status": "completed", "query": ads_query, "response": response,
            "has_more": response["numFound"] > start + len(response["docs"]),
        }
    if name == "sciverse":
        async def retrieve():
            return await call_with_retry(
                lambda: call_sciverse(
                    "search_papers", token=credential, timeout=timeout, query=query,
                    collection="papers", page=page, page_size=limit,
                    impact_boost="MILD", **years,
                ),
                timeout=timeout,
            )

        response = asyncio.run(retrieve())
        # Keep the original parsed response even when its metadata is invalid.
        # The shared validator checks fresh and cached responses identically.
        rows = response.get("results") if isinstance(response, dict) else None
        total = response.get("total_count") if isinstance(response, dict) else None
        try:
            total = sciverse_result_count(total)
        except ValueError:
            total = None  # Retain the raw response for the shared validator.
        has_more = (
            total > start + len(rows)
            if type(total) is int and total >= 0 and isinstance(rows, list)
            else None
        )
        return {"status": "completed", "query": query, "response": response, "has_more": has_more}
    if name == "arxiv":
        response = search_arxiv(query, limit, timeout, start=start)
        return {
            "status": "completed", "query": arxiv_query(query), "response": response,
            "has_more": response["numFound"] > start + len(response["docs"]),
        }
    if name == "openalex":
        response = search_openalex(query, limit, timeout, page=page)
        return {
            "status": "completed", "query": query, "response": response,
            "has_more": response["total_count"] > start + len(response["results"]),
        }
    if name == "crossref":
        response = search_crossref(
            query, limit, timeout, start=start,
            year_from=request["year_from"], year_to=request["year_to"],
        )
        total, rows = response["total_count"], response["results"]
        has_more = total > start + len(rows) if type(total) is int and isinstance(rows, list) else None
        return {"status": "completed", "query": query, "response": response, "has_more": has_more}
    if name == "semantic_scholar":
        if start >= SEMANTIC_SCHOLAR_SEARCH_LIMIT:
            return {"status": "unavailable", "reason": "Semantic Scholar exposes only the first 1,000 relevance results"}
        response = search_semantic_scholar(
            query, limit, timeout, token=credential, start=start,
            year_from=request["year_from"], year_to=request["year_to"],
        )
        next_offset = response["next"]
        if next_offset is not None and (type(next_offset) is not int or next_offset <= start):
            return {
                "status": "deferred", "query": response["query"], "response": response,
                "metadata_error": True, "error": {"code": "invalid_provider_pagination"},
            }
        return {
            "status": "completed", "query": response["query"], "response": response,
            "has_more": next_offset is not None and next_offset < SEMANTIC_SCHOLAR_SEARCH_LIMIT,
        }
    raise ValueError(f"Unsupported literature provider: {name}")
