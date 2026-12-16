# Agent Notes

Start by reading the relevant existing module before changing behavior. Keep edits narrow and aligned with nearby v2 patterns.

## Commands

- Setup: `uv sync`; install the task runner with `uv tool install rust-just` if `just` is missing.
- Focused checks: `just lint`, `just ty`, `just build`.
- `just check` runs `lint -> format -> ty`; it is not read-only because `format` runs `ruff format whitson_pvt_sdk/`.
- `just all` regenerates models, applies lint fixes/formatting, typechecks, then builds.

## Tests

- Run the test suite with `just test`; it executes `uv run pytest tests/ -v`.
- Run coverage with `just test-cov`; it executes `uv run pytest tests/ -v --cov=whitson_pvt_sdk --cov-report=term-missing`.
- Prefer `just test` over invoking pytest directly unless you are intentionally running a focused subset.

## Codegen

- Treat `whitson_pvt_sdk/_generated/**` as generated output; `whitson_pvt_sdk/v2/models/__init__.py` is a hand-maintained re-export of the generated models.
- Regenerate only when a live local API is available at `http://localhost:4000`; use `just generate v2` or `just generate-all`, which fetch `http://localhost:4000/external/{version}/docs/openapi.json`.
- Without a live API, pass a saved spec: `uv run python scripts/generate_sdk.py v2 --openapi path/to/openapi.json`.
- Schemas reachable from any response get `extra="ignore"` even when the spec sets `additionalProperties: false`, so additive server changes do not break installed clients; request-only schemas keep `extra="forbid"`.
- 1.x sends only legacy client credentials, which have every scope. Updates the spec answers with a union (an id-only model without the read scope, or the full model) return the full model through `OVERRIDES`; the generator refuses a union response without one.
- `SURFACE_PINS` in `scripts/sdk_generator/config.py` keeps the 1.4.0 public surface when the spec changes: schemas the spec dropped, const defaults, properties full-access credentials always receive, response schemas read as the schema they extend, and properties that also accept the type they had in 1.4.0. A pin that no longer matches the spec stops generation.
- The `integers` pin is the one deliberate departure from the 1.4.0 surface: the API declares a well's six geology ids (`formation_id`, `formation_zone_id`, `field_id`, `field_segment_id`, `basin_id`, `sub_basin_id`) as `number | null` by mistake for integer foreign keys, so the pin corrects them from `float | None` to `int | None` on reads (`GetWellModel`, `GetWellSimpleModel`) and requests (`CreateWellModel`, `UpdateWellModel`, `UpdateWellItemModel`), thirty fields in all. Generation refuses once the spec no longer declares them `number | null`; when the API declares them integers, remove the pin.
- The repo-specific generator lives in `scripts/sdk_generator/`. It runs `ruff check --fix --select I,F401` and `ruff format` on rendered endpoint/resource files, so generated files should not require a second formatting pass.
- Put hand-maintained shared models in `whitson_pvt_sdk/shared/models.py`; avoid hand-editing generated files unless intentionally patching generated output when the API spec is unavailable.
- Authentication is excluded from generated resources via `EXCLUDED_RESOURCES`; keep auth as transport infrastructure, not as `client.authentication`.

## Architecture

- Public entrypoint is `WhitsonPVTClient` in `whitson_pvt_sdk/__init__.py`; it wires `v2` resources, rejects `version="v1"` (removed in 1.4.0; 1.3.x still supports it), and exposes `get_access_token()` for explicit token reuse.
- `HTTPTransport` owns the `base_url.rstrip('/') + /external/{version}` prefix, bearer auth, token caching, timeouts, conservative GET retries, retry timing from rate-limit headers, error mapping, JSON parsing, bytes downloads, and multipart uploads.
- Public resource classes in `whitson_pvt_sdk/v2/resources.py` usually re-export generated facades from `whitson_pvt_sdk/_generated/v2/resources.py`; put manual SDK conveniences there by subclassing/wrapping generated classes.
- Generated resource methods use SDK-shaped names (`list`, `get`, `create`, `update`, `create_bulk`, `update_bulk`) while lower-level generated module functions keep OpenAPI operation IDs.
- v2 list endpoints use paginated models for regions/projects/fluid models/black oil tables/wells.
- Report import/export is special: export returns raw zip bytes plus a synthetic filename, and import/preflight upload `archive.zip` with optional `meta_data` serialized from `ImportArchiveOptions`.
- Configure retries and timeouts on `WhitsonPVTClient(...)` with `RetryConfig`, `timeout`, and `file_timeout`; default retries apply only to `GET`/downloads and retry `408`, `429`, `500`, `502`, `503`, and `504`.

## Endpoint Wrappers

For new endpoint wrappers or generator behavior:

1. Prefer changing `scripts/sdk_generator/` and regenerating over hand-editing generated endpoint/resource files.
2. Call `HTTPTransport.get`, `post`, `put`, `get_bytes`, or `post_multipart`.
3. Serialize Pydantic inputs with `model_dump(exclude_unset=True)`.
4. Validate structured responses with the generated model's `model_validate`.
5. Add or update the matching generated resource facade method through generator inference or `OVERRIDES` when the endpoint exists in OpenAPI.

For SDK-only conveniences or compatibility shims that are not OpenAPI-derived, add them to `whitson_pvt_sdk/v2/resources.py`, not `_generated/**`.

## Final Checks

Before finishing a change, run the narrowest applicable checks: `just test`, `just lint`, `just ty`, and/or `just build`.

Mention if a check was skipped because it would format, regenerate code, require the local API, or depend on missing tooling.
