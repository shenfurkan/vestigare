"""Bounded XML parsing for untrusted provider payloads."""

# pyright: reportAttributeAccessIssue=false, reportMissingTypeStubs=false, reportUnknownArgumentType=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportUnknownVariableType=false
from __future__ import annotations

from collections.abc import Iterator
from typing import Protocol, cast, overload

from lxml import etree


class XmlElement(Protocol):
    tag: str

    def find(self, path: str, namespaces: dict[str, str] | None = None) -> XmlElement | None: ...

    def findall(self, path: str, namespaces: dict[str, str] | None = None) -> list[XmlElement]: ...

    @overload
    def findtext(self, path: str, default: str, namespaces: dict[str, str] | None = None) -> str: ...

    @overload
    def findtext(
        self, path: str, default: None = None, namespaces: dict[str, str] | None = None
    ) -> str | None: ...

    def get(self, key: str, default: str | None = None) -> str | None: ...

    def iter(self, tag: str | None = None) -> Iterator[XmlElement]: ...

    def itertext(self) -> Iterator[str]: ...


def parse_xml(payload: bytes) -> XmlElement:
    """Parse provider XML without network access, entities or DTDs."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    root = etree.fromstring(payload, parser=parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("Provider XML must not contain a DTD")
    return cast(XmlElement, root)
