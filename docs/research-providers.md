# Research provider guide

Vestigare 1.0 uses bounded provider windows. `vestigare capabilities --json` reports
local configuration. It does not probe the network. Use `--provider` once per
allowed source. Additional metadata services require explicit selection. For new online research
plans, verified DOI PDF fallback is enabled by default. Use `--oa-only` to turn
it off independently of the discovery provider list. Provider failures,
missing keys and budget exclusions are recorded separately from empty results.
Services may change their limits. Check current terms before scheduling queries,
sharing derived data or redistributing articles. A public API or open landing
page does not grant redistribution rights for every document.

| Provider | Access and pagination | Scope and terms | Integration check |
|---|---|---|---|
| [arxiv](https://info.arxiv.org/help/api/tou.html) | Public, start and maximum results, one call at a time with three seconds between requests | Preprints, PDFs and original source archives, retain item licenses | Public benchmark |
| [crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/) | Public, offset and rows. Exact DOI records include references and updates when deposited | Check rights on abstracts and attached content | Live smoke test and public benchmark |
| [ads](https://ui.adsabs.harvard.edu/help/search/) | Existing SciX or ADS token, start and rows. Account limits apply | Advanced queries, bibcode resolution and open ADS-hosted PDFs under service terms | Credential-dependent |
| [sciverse](https://sciverse.space/) | SDK included, API key required. Metadata, semantic hits and bounded context reads | Use only within your account entitlement | Credential-dependent |
| [openalex](https://help.openalex.org/api/authentication/) and [openalex_semantic](https://help.openalex.org/api/semantic-search/) | Optional OPENALEX_API_KEY. Page and per_page, semantic windows capped to two pages of 25, paced at one per second | [Estimated $0.001 per search](https://help.openalex.org/access/example-costs/), explicit cost allowance required. Metadata terms do not extend to attached content | Request and budget fixtures |
| [semantic_scholar](https://api.semanticscholar.org/api-docs/graph) and [recommendations](https://api.semanticscholar.org/api-docs/recommendations) | Optional SEMANTIC_SCHOLAR_API_KEY or S2_API_KEY. Shared quota, offset and limit for relevance, bounded POST for positive and negative seeds | [API terms](https://www.semanticscholar.org/product/api/license) apply | Recommendation fixture |
| [opencitations](https://api.opencitations.net/index/v2/) | Public or OPENCITATIONS_TOKEN, 180 requests/minute. Bounded slice of a returned relation list | Open citation data. Citations indicate linkage only | Live public reference query |
| [openaire](https://graph.openaire.eu/docs/apis/graph-api-v4/) | Public or OPENAIRE_TOKEN. Page and page_size within first 10,000 records. Use discover project or repository for those entity types | [Graph attribution terms](https://graph.openaire.eu/docs/license/) | Live product search |
| [datacite](https://support.datacite.org/docs/connecting-to-works) | Public [quota](https://support.datacite.org/docs/rate-limit) of 500 unidentified requests in five minutes. Numbered pages or direct DOI | Follow related identifiers. Check rights on the linked resource | Fixture passed, public requests timed out |
| [core](https://core.ac.uk/services/api) | CORE_API_KEY, offset and limit, account quota | Repository works and any text supplied by the API under applicable terms | Credential-dependent |
| [europe_pmc](https://europepmc.org/RestfulWebService) | Public. First cursor window for search, page and pageSize for citations | Full text via open PMCID records, check individual licenses | Live search |
| [openreview](https://docs.openreview.net/) | Public v2 notes, offset and limit, discard replies | Venue labels are provisional. Submission status may be unknown | Endpoint reached, no qualifying submission in probe |
| [inspire](https://inspirehep.net/) | Public literature, page and size | HEP publications and collaborations. Check credit and document terms | Live search |
| [ntrs](https://ntrs.nasa.gov/api/openapi) | Public citation search, page.size and page.from | Respect record distribution and copyright fields | Live search |
| [simbad](https://astroquery.readthedocs.io/en/latest/simbad/simbad.html) | Public TAP TOP window, separate alias and bibliography calls | Acknowledge CDS and the original works | Parser fixture, live endpoint unavailable here |
| [vizier](https://vizier.cfa.harvard.edu/doc/asu-summary.htx) | Public ASU TSV metadata window with -out.max | Catalog title to bibcode, acknowledge CDS and the original catalog | Parser fixture, live endpoint unavailable here |
| [exoplanet](https://exoplanetarchive.ipac.caltech.edu/docs/API_PS_columns.html) and [spectra](https://exoplanetarchive.ipac.caltech.edu/docs/atmospheres/atmospheres_columns.html) | Public TAP TOP windows with no default-row restriction | Preserve planet and star reference columns separately and cite NASA Exoplanet Archive and original studies | Both live tests passed |
| [zenodo](https://developers.zenodo.org/) | Public records, page and size | Keep resource type, license, related DOIs and eligible publication PDFs | Live search, PDF fixture |
| [dryad](https://datadryad.org/help/guides/search) | Public search, page and per_page | Dataset and reported publication or preprint identifiers | Live search |
| [figshare](https://docs.figshare.com/v2/) | Public article search POST, page and page_size | Link deposits to resource DOIs where reported | Fixture passed, TLS failed here |
| [hal and hal_theses](https://api.archives-ouvertes.fr/docs/search) | Public search, start and rows | The thesis filter uses docType_s:THESE | Fixture passed, TLS failed here |
| [dblp](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/) | Publication search, h and f, application ID | Computer science publications and methods | Live search |
| [osti](https://www.osti.gov/api/v1/docs) | Public search, rows and page | US Department of Energy publications, reports and explicit public full-text links | Live search, PDF fixture |
| [archive_org](https://archive.org/advancedsearch.php) | Public text metadata, rows and page | Includes historical records and arXiv IDs. Check item terms | Live search |
| [mast](https://ui.adsabs.harvard.edu/help/data_faq/) | ADS token, start and rows | Selected ADS mission bibliographies including HST, JWST, Kepler and TESS | ADS fixture |
| [ascl](https://ascl.net/) | ADS token, start and rows | Software records filtered by the ASCL bibstem in ADS | ADS fixture |
| [orcid](https://info.orcid.org/documentation/api-tutorials/api-tutorial-read-data-on-a-record/) | One public works window for an exact ORCID iD | Take only self DOIs. A public listing alone cannot verify authorship | Live public record |
| [oai](https://www.openarchives.org/OAI/openarchivesprotocol.html) | One GetRecord request with oai_dc | arXiv, Zenodo, MIT DSpace, HAL. Local XML imports also accept ListRecords from other institutions | Live arXiv GetRecord, MIT and Zenodo Identify |
| annas_archive | Explicit title search, HTML window | File listings for manual review. Response formats and availability can vary | HTML fixture |

The Sci-Hub and Anna's Archive PDF routes use the verified DOI after the
public PDF routes. These are retrieval options separate from keyword
search. A document must match the DOI before retention in `research`.
The archive tests use synthetic pages and PDFs. No archive access or
live solver success is implied. See [FlareSolverr setup](../README.md#flaresolverr-setup)
for native installation and service configuration.

The live checks cover selected endpoints from one environment. Account-specific
quotas, third-party licenses, every page boundary and full-text access still
need validation for the intended deployment. HTTP failures are surfaced to
the caller. Use the provider's recovery advice before retrying. Services with
unpriced or private account arrangements should only be used with existing
non-billable access. The cost counter covers the priced OpenAlex calls above.

## Second wave

The [MAST mission lists](https://archive.stsci.edu/publishing/mission-publications-mailing-list)
may contain newer records than the indexed ADS collections. Compare these
and the following candidates on a held-out set before adding new defaults. Record unique relevant works, duplicates, time, request cost,
missing fields, identity errors and the availability of licensed text.

- Compare repository results against DataCite relationship traversal.
- Measure dissertation and institution-specific coverage using local OAI-PMH exports.
- Evaluate ORCID for disambiguation against known author groups.
- Compare PubMed, NCBI resources and Europe PMC on interdisciplinary questions.
- Measure the contribution of bioRxiv, medRxiv and related preprint servers to version detection.
- Compare DBLP and ACL Anthology against existing methods coverage.
- Evaluate software registries and public software citation metadata against imported ASCL identifiers.
