# R21 FIX-02 / FIX-03 / FIX-06 — AGTools (AGPilot0006)

Branch `feat/r21-document-knowledge-engine`. Every fix below was found by editing a real
DOCX/XLSX/PPTX/PDF produced by the same library the engine reads, then re-reading the result.

## FIX-02 — Office reader/writer preservation

| Defect | Effect | Fix |
| --- | --- | --- |
| `pptx_engine._shape_node` read `shape.placeholder_format` unconditionally | reading any deck that mixes placeholders with an added text box raised `ValueError: shape is not a placeholder` — i.e. **every deck produced by `create_pptx` could not be read back** | `_placeholder_type()` guards the property (text box → `None`) |
| `docx_engine._replace_in_paragraph` (`all_occurrences=False`) replaced every occurrence inside each run and counted the *replacement* text | a single-occurrence edit silently rewrote the whole paragraph and reported a wrong count | run-aware replacement, at most one occurrence per paragraph, real occurrence count |
| `xlsx_engine.create_xlsx(template=…)` started at `A1` | generated content overwrote the template's header/data the template was chosen for | content starts below the template's used range (`start_row=` overrides) |
| `xlsx_engine.apply_xlsx` `set_cell` on a non-anchor merged cell | openpyxl raised `AttributeError` and aborted the rest of the batch | the operation is skipped with `set_cell:merged_cell:<range>` and the batch continues |
| cached formula results vanished after any edit | silent data loss: numbers disappeared until Excel recalculated | `cached_values_dropped:<n>` warning reports exactly how many cached values the save drops; the formulas themselves survive |
| `pptx_engine` replace_text ignored table cells and speaker notes | document-wide replace left stale values in tables/notes | tables and notes are included, run formatting kept, occurrence count fixed |
| `pptx_engine` insert_image with an out-of-range slide | `IndexError` or a silent write to the wrong slide | skipped with `slide_out_of_range` |
| `create_pptx` put every block on one slide | a multi-slide spec produced a single slide | `page_break` starts a new slide; one logical slide per spec entry |

Tests: `tests/test_knowledge_preservation.py` (8) — single/all-occurrence DOCX replace with
formatting and untouched parts, template preservation, merged-cell skip + batch continuation,
cached-value warning (fixture carries a real cached `<v>` in the sheet XML), PPTX table/notes
replacement and out-of-range image.

## FIX-03 — Vision runtime

`GatewayVisionAnalyzer` (in `app/knowledge/vision.py`) is the real call: it posts the image to
the AI Gateway's `POST /internal/{route}/chat/completions` as an OpenAI-style
`image_url` data URL, with the route token, `stream: false`, and **no model name** (the Gateway
route owns the model; the capability file names what that route runs).

- `VisionEngine.from_settings()` binds it only when a URL and token are configured **and** the
  capability file says Vision is available. Otherwise `status()` reports `analyzer_not_bound` and
  nothing is sent anywhere.
- An injected analyzer always wins (the test boundary).
- Gateway failure → `vision_failed:<ErrorType>` with the OCR/text fallback; the provider's text is
  never copied into the answer, and no description is invented.
- Empty answer → `vision_empty_answer`; empty image → `empty_image`.
- Settings: `KNOWLEDGE_VISION_GATEWAY_URL` (falls back to `AGTOOLS_GATEWAY_URL`),
  `KNOWLEDGE_VISION_GATEWAY_ROUTE` (default `hd2ai-admin`), `KNOWLEDGE_VISION_GATEWAY_TOKEN`,
  `KNOWLEDGE_VISION_TIMEOUT_SECONDS` (default 60).

Tests: `tests/test_knowledge_vision_runtime.py` (6) — wire shape, settings binding, capability
denial means zero calls, sanitised failure, empty answer vs empty image.

## FIX-06 — R3 office capability surface

New additive router `app/api/v1/r3_office.py` (`r3-office/v1`), mounted with the knowledge
surface when `KNOWLEDGE_ENABLED`:

| Method · Path | Capability | Engine |
| --- | --- | --- |
| `GET /api/v1/r3/office/capabilities` | manifest (`provided` / `elsewhere`) | — |
| `POST /api/v1/xlsx/analyze` | `office.xlsx.analyze` | `xlsx_engine` (cached values read, no recalculation) |
| `POST /api/v1/docx/compare` | `office.docx.compare` | `docx_engine` (paragraph or run granularity) |
| `POST /api/v1/pptx/generate` | `office.pptx.generate` | `pptx_engine.create_pptx` + stored document |

- Envelope: `{"capability", "ok", "untrusted", "data"}`; body `{"capability","params"}` as R3's
  `RuntimeOfficeAdapter` sends, with a flat body also accepted. A mismatched capability echo is
  `422 unknown_capability`; missing parameters are `422 missing_parameter`.
- Ownership follows the `dk/v1` rule (`_authorize`): admin scope sees all, documents without an
  owner are legacy, a mismatch is `404 document_not_found` so document ids cannot be probed.
- Identity: the adapter sends `X-HD2Lab-User`/`X-HD2Lab-Tenant`; AGTools normally reads
  `X-Owner-Id`/`X-Tenant-Id`. Both are honoured, so the R3 adapter does not fall back to
  `default_user`.
- `workspace.rag.search` / `workspace.file.write` are reported as `elsewhere: agcore`.

Tests: `tests/test_r3_office_api.py` (6).

## Verification

```
cd /workspace/worktrees/r21-AGPilot0006 && python3 -m pytest tests/ -q
# 2 failed, 117 passed — both failures pre-exist on base 6d0f57f:
#   tests/test_api.py::test_root_page (page copy)
#   tests/test_search_engine.py::test_track_a_web_search_fallback_cache_and_admin_api (external web search)
```

## Remaining gates

- Real-model Vision output (quality, OCR accuracy) needs a deployment with the Gateway route and
  provider credentials; the wire contract and failure paths are covered here.
- `replace_image` in PPTX still reports `identify_shape_first` (shape identity is a separate
  contract); PPTX charts cannot be generated by python-pptx, so `add_chart` stays DOCX/XLSX-only.
- R3 must flip its manifest to `provided` and wire one adapter per service; see
  `Server-HQ/docs/r21/R3_CAPABILITY_INTERFACE.md` §5–6.
