"""Bounded object and reference-specific parameter queries."""

from __future__ import annotations

import csv
from html import unescape
from urllib.parse import unquote

from vestigare.providers.ads import ADS_BIBCODE_PATTERN

NASA = "https://exoplanetarchive.ipac.caltech.edu/TAP/sync"
SIMBAD = "https://simbad.cds.unistra.fr/simbad/sim-tap/sync"
VIZIER = "https://vizier.cds.unistra.fr/viz-bin/asu-tsv"
PARAMETERS = {
    "pl_orbper": ("orbital period", "day"),
    "pl_orbsmax": ("semi-major axis", "au"),
    "pl_orbeccen": ("eccentricity", "dimensionless"),
    "pl_orbincl": ("inclination", "deg"),
    "pl_radj": ("planet radius", "R_J"),
    "pl_bmassj": ("planet mass or minimum mass", "M_J"),
    "pl_eqt": ("equilibrium temperature", "K"),
    "pl_tranmid": ("transit midpoint", "day"),
    "st_teff": ("stellar effective temperature", "K"),
    "st_rad": ("stellar radius", "R_sun"),
    "st_mass": ("stellar mass", "M_sun"),
    "st_met": ("stellar metallicity", "dex"),
    "st_logg": ("stellar log gravity", "dex"),
}


def tap(name: str, value: str, limit: int) -> tuple[str, dict]:
    escaped = value.replace("'", "''")
    if name == "vizier":
        return VIZIER, {
            "-source": "METAcat",
            "-out": "name,title,bibcode",
            "title": f"*{value}*",
            "-out.max": limit,
        }
    if name == "simbad":
        query = (
            f"SELECT TOP {limit} r.bibcode,r.title,r.doi,r.year FROM ident i "  # nosec B608 - values are escaped above
            "JOIN has_ref h ON i.oidref=h.oidref JOIN ref r ON h.oidbibref=r.oidbib "
            f"WHERE i.id='{escaped}' ORDER BY r.year DESC"
        )
    elif name == "aliases":
        query = f"SELECT TOP {limit} a.id FROM ident i JOIN ident a ON a.oidref=i.oidref WHERE i.id='{escaped}'"  # nosec B608 - values are escaped above
    elif name == "spectra":
        query = (
            f"select top {limit} pl_name,bibcode,instrument,facility,spec_type,spec_path "  # nosec B608 - values are escaped above
            f"from spectra where pl_name='{escaped}'"
        )
    else:
        columns = ",".join(k + suffix for k in PARAMETERS for suffix in ("", "err1", "err2", "lim"))
        query = (
            f"select top {limit} pl_name,hostname,pl_refname,st_refname,pl_bmassprov,"  # nosec B608 - values are escaped above
            f"pl_tsystemref,st_metratio,{columns} from ps where pl_name='{escaped}' or hostname='{escaped}'"
        )
    return (
        SIMBAD if name in {"simbad", "aliases"} else NASA,
        {"request": "doQuery", "lang": "adql", "format": "json", "query": query},
    )


def astronomy(name: str, value: str, response: dict | list | str) -> list[dict]:
    if name == "vizier":
        if not isinstance(response, str) or "bibcode" not in response or "#ERROR" in response:
            raise ValueError("Invalid catalog response")
        rows = csv.reader((s for s in response.splitlines() if not s.startswith("#")), delimiter="\t")
        return [
            {"bibcode": r[2].strip(), "title": r[1].strip(), "dataset": r[0].strip()}
            for r in rows
            if len(r) >= 3 and ADS_BIBCODE_PATTERN.fullmatch(r[2].strip())
        ]
    if name in ("aliases", "simbad"):
        keys = [c["name"].lower() for c in response["metadata"]]
        return [{**dict(zip(keys, row, strict=True)), "object": value} for row in response["data"]]
    if name == "spectra":
        return [
            {
                "bibcode": r["bibcode"],
                "instrument": r["instrument"],
                "dataset": r["spec_path"],
                "object": r["pl_name"],
                "spectrum": r["spec_type"],
                "facility": r["facility"],
            }
            for r in response
            if r.get("bibcode")
        ]
    records = []
    for index, row in enumerate(response):
        for prefix in ("pl", "st"):
            ref = row.get(prefix + "_refname") or ""
            match = ADS_BIBCODE_PATTERN.search(unquote(unescape(ref)))
            target = row["pl_name"] if prefix == "pl" else row["hostname"]
            items = []
            for key, (quantity, unit) in PARAMETERS.items():
                if not key.startswith(prefix) or row.get(key) is None:
                    continue
                items.append(
                    dict(
                        quantity=quantity,
                        value=str(row[key]),
                        unit=unit,
                        object=target,
                        uncertainty=[row.get(key + "err1"), row.get(key + "err2")],
                        limit=row.get(key + "lim"),
                        source="NASA Exoplanet Archive",
                        location=f"ps[{index}].{key}",
                        reference=ref,
                        method="archive column",
                        assumptions={k: row.get(k) for k in ("pl_bmassprov", "pl_tsystemref", "st_metratio")},
                    )
                )
            if items and ref:
                records.append(
                    {
                        "bibcode": match[0] if match else None,
                        "provider_id": ref,
                        "object": target,
                        "measurements": items,
                        "reference": ref,
                    }
                )
    return records
