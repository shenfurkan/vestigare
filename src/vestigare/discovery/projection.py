"""Compatibility re-exports for literature result projection."""

from vestigare.providers.projection import (
    _check_metadata,
    _integer,
    _is_arxiv_doi,
    _metadata_list,
    _normalise,
    _project,
    _provider_rows,
    _text,
    filter_literature_role,
)

__all__ = [
    "_check_metadata",
    "_integer",
    "_is_arxiv_doi",
    "_metadata_list",
    "_normalise",
    "_project",
    "_provider_rows",
    "_text",
    "filter_literature_role",
]
