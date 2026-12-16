import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, cast
from urllib.request import urlopen

from datamodel_code_generator.parser.base import title_to_class_name

from sdk_generator.config import EXCLUDED_RESOURCES, HTTP_METHODS, OVERRIDES
from sdk_generator.models import (
    BodyKind,
    Endpoint,
    EndpointParam,
    HTTPMethod,
    SurfacePins,
    Version,
)
from sdk_generator.naming import singular, to_snake

JsonObject = dict[str, Any]

SCHEMA_REF_PREFIX = "#/components/schemas/"


def load_openapi(
    version: str,
    openapi_path: Path | None,
    base_url: str,
) -> JsonObject:
    if openapi_path:
        spec = json.loads(openapi_path.read_text())
        return normalize_schema_titles(spec)

    url = f"{base_url.rstrip('/')}/{version}/docs/openapi.json"
    with urlopen(url, timeout=30) as response:
        spec = json.loads(response.read().decode())
        return normalize_schema_titles(spec)


def normalize_schema_titles(spec: JsonObject) -> JsonObject:
    normalized = deepcopy(spec)
    components = normalized.get("components")
    if not isinstance(components, dict):
        return normalized
    raw_schemas = components.get("schemas")
    if not isinstance(raw_schemas, dict):
        return normalized
    schemas = cast(dict[str, Any], raw_schemas)

    renames: dict[str, str] = {}
    for name, schema in list(schemas.items()):
        if not isinstance(schema, dict):
            continue
        title = schema.get("title")
        if not isinstance(title, str):
            continue
        schema_name = schema_name_from_title(title)
        if schema_name == name:
            continue
        if schema_name in schemas and schemas[schema_name] != schema:
            continue
        if schema_name in schemas:
            del schemas[name]
        else:
            schemas[schema_name] = schemas.pop(name)
        renames[name] = schema_name

    rewrite_schema_refs(normalized, renames)
    return normalized


def pin_surface(spec: JsonObject, pins: SurfacePins) -> JsonObject:
    pinned = deepcopy(spec)
    schemas = pinned["components"]["schemas"]

    for name, schema in pins.kept_schemas.items():
        if name in schemas:
            raise SystemExit(f"Kept schema {name} is in the OpenAPI document again")
        schemas[name] = deepcopy(schema)

    for schema_name, property_name in pins.const_defaults:
        schema, prop = pinned_property(schemas, schema_name, property_name)
        required = schema.get("required", [])
        if "const" not in prop or "default" in prop or property_name not in required:
            raise SystemExit(f"{schema_name}.{property_name} is no longer a required const")
        prop["default"] = prop["const"]
        schema["required"] = [name for name in required if name != property_name]

    for schema_name, property_name in pins.required:
        schema, _ = pinned_property(schemas, schema_name, property_name)
        required = schema.get("required", [])
        if property_name in required:
            raise SystemExit(f"{schema_name}.{property_name} is no longer an optional property")
        schema["required"] = [*required, property_name]

    for name, substitute in pins.substitutes.items():
        if missing := [schema for schema in (name, substitute) if schema not in schemas]:
            raise SystemExit(
                f"{name} no longer extends {substitute}: "
                f"{', '.join(missing)} is not in the OpenAPI document"
            )
        schema, kept = schemas.pop(name), schemas[substitute]
        if any(
            schema.get("properties", {}).get(prop) != value
            for prop, value in kept.get("properties", {}).items()
        ) or not set(kept.get("required", [])) <= set(schema.get("required", [])):
            raise SystemExit(f"{name} no longer extends {substitute}")

    for (schema_name, property_name), (spec_type, kept_type) in pins.widened.items():
        _, prop = pinned_property(schemas, schema_name, property_name)
        if prop.get("$ref") != f"{SCHEMA_REF_PREFIX}{spec_type}":
            raise SystemExit(f"{schema_name}.{property_name} is no longer {spec_type}")
        if kept_type not in schemas:
            raise SystemExit(
                f"{schema_name}.{property_name} cannot also accept {kept_type}: "
                f"{kept_type} is not in the OpenAPI document"
            )
        prop["anyOf"] = [{"$ref": prop.pop("$ref")}, {"$ref": f"{SCHEMA_REF_PREFIX}{kept_type}"}]

    for schema_name, property_name in pins.integers:
        _, prop = pinned_property(schemas, schema_name, property_name)
        if prop.get("anyOf") != [{"type": "number"}, {"type": "null"}]:
            raise SystemExit(f"{schema_name}.{property_name} is no longer number | null")
        prop["anyOf"] = [{"type": "integer"}, {"type": "null"}]

    replace_strings(
        pinned,
        {
            f"{SCHEMA_REF_PREFIX}{name}": f"{SCHEMA_REF_PREFIX}{substitute}"
            for name, substitute in pins.substitutes.items()
        },
    )
    return pinned


def pinned_property(
    schemas: JsonObject, schema_name: str, property_name: str
) -> tuple[JsonObject, JsonObject]:
    schema = schemas.get(schema_name)
    if schema is None or property_name not in schema.get("properties", {}):
        raise SystemExit(f"{schema_name}.{property_name} is not in the OpenAPI document")
    return schema, schema["properties"][property_name]


def replace_strings(value: Any, replacements: dict[str, str]) -> None:
    children = value.items() if isinstance(value, dict) else enumerate(value)
    for key, child in children:
        if isinstance(child, str) and child in replacements:
            value[key] = replacements[child]
        elif isinstance(child, dict | list):
            replace_strings(child, replacements)


def rewrite_schema_refs(value: Any, renames: dict[str, str]) -> None:
    if isinstance(value, dict):
        ref = value.get("$ref")
        if isinstance(ref, str):
            value["$ref"] = rename_schema_ref(ref, renames)
        for child in value.values():
            rewrite_schema_refs(child, renames)
    elif isinstance(value, list):
        for child in value:
            rewrite_schema_refs(child, renames)


def schema_name_from_title(title: str) -> str:
    if title.isidentifier():
        return title
    return title_to_class_name(title)


def rename_schema_ref(ref: str, renames: dict[str, str]) -> str:
    name = ref.removeprefix(SCHEMA_REF_PREFIX)
    if name == ref:
        return ref

    while name in renames:
        name = renames[name]
    return f"{SCHEMA_REF_PREFIX}{name}"


def parse_endpoints(version: str, spec: dict[str, Any]) -> list[Endpoint]:
    schemas = spec.get("components", {}).get("schemas", {})
    endpoints: list[Endpoint] = []
    for raw_path, path_item in spec.get("paths", {}).items():
        path_params = parse_params(path_item.get("parameters", []), schemas)
        for method, operation in path_item.items():
            if method not in HTTP_METHODS:
                continue
            _validate_operation(method, raw_path, operation)
            params = [*path_params, *parse_params(operation.get("parameters", []), schemas)]
            inferred = infer_endpoint(version, method, raw_path, operation, params, schemas)
            endpoint = apply_override(inferred)
            if endpoint.resource in EXCLUDED_RESOURCES:
                continue
            _validate_endpoint(endpoint, inferred.response_model, schemas)
            endpoints.append(endpoint)
    return endpoints


def _validate_operation(method: str, path: str, operation: dict[str, Any]) -> None:
    if "$ref" in operation:
        raise SystemExit(f"Unsupported $ref operation at {method.upper()} {path}")
    responses = operation.get("responses") or {}
    for status in ("200", "201", "202", "204", "default"):
        if status in responses:
            break
    else:
        raise SystemExit(f"No recognized response status at {method.upper()} {path}")


def infer_endpoint(
    version: str,
    method: str,
    path: str,
    operation: dict[str, Any],
    params: list[EndpointParam],
    schemas: JsonObject,
) -> Endpoint:
    request_model = schema_ref_name(request_schema(operation))
    response_model = schema_ref_name(response_schema(operation))
    body_kind: BodyKind = "none"
    if has_multipart_body(operation):
        body_kind = "multipart"
    elif request_model:
        body_kind = "root_list" if request_model.endswith("ListModel") else "model"

    resource = infer_resource(path, operation)
    function_name = infer_function_name(method, path, resource, operation)

    pagination = infer_pagination(response_model, params, schemas)
    return Endpoint(
        version=cast(Version, version),
        resource=resource,
        function_name=function_name,
        public_method_name=infer_public_method_name(
            function_name, resource, method, path, body_kind
        ),
        http_method=cast(HTTPMethod, method),
        path=path,
        path_params=[p for p in params if p.location == "path"],
        query_params=[p for p in params if p.location == "query"],
        request_model=request_model,
        response_model=response_model,
        body_kind=body_kind,
        return_kind=(
            "none"
            if "204" in operation.get("responses", {})
            and not any(status in operation["responses"] for status in ("200", "201", "202"))
            else "model"
        ),
        pagination_items_field=pagination[0] if pagination else None,
        pagination_item_model=pagination[1] if pagination else None,
    )


def infer_pagination(
    response_model: str | None,
    params: list[EndpointParam],
    schemas: JsonObject,
) -> tuple[str, str] | None:
    if response_model is None:
        return None
    if not {"cursor", "limit"}.issubset({param.python_name for param in params}):
        return None

    response_schema = schemas.get(response_model)
    if not isinstance(response_schema, dict):
        return None
    properties = response_schema.get("properties")
    if not isinstance(properties, dict) or "pagination" not in properties:
        return None

    list_fields: list[tuple[str, str]] = []
    for name, schema in properties.items():
        if not isinstance(schema, dict) or schema.get("type") != "array":
            continue
        item_model = schema_ref_name(schema.get("items"))
        if item_model is not None:
            list_fields.append((to_snake(name), item_model))

    if len(list_fields) != 1:
        return None
    return list_fields[0]


def parse_params(raw_params: list[dict[str, Any]], schemas: JsonObject) -> list[EndpointParam]:
    params: list[EndpointParam] = []
    for raw in raw_params:
        if "$ref" in raw:
            continue
        location = raw.get("in")
        if location not in {"path", "query"}:
            continue
        name = raw["name"]
        params.append(
            EndpointParam(
                name=name,
                location=cast(Literal["path", "query"], location),
                python_name=to_snake(name),
                python_type=schema_python_type(raw.get("schema", {}), schemas),
                required=bool(raw.get("required", location == "path")),
            )
        )
    return params


def apply_override(endpoint: Endpoint) -> Endpoint:
    version_key = (endpoint.version, endpoint.http_method, endpoint.path)
    wildcard_key = ("*", endpoint.http_method, endpoint.path)
    override = OVERRIDES.get(version_key) or OVERRIDES.get(wildcard_key)
    if not override:
        return endpoint

    data = endpoint.model_dump()
    data.update(override.model_dump(exclude_none=True))
    return Endpoint.model_validate(data)


def _validate_endpoint(
    endpoint: Endpoint, inferred_response_model: str | None, schemas: JsonObject
) -> None:
    if endpoint.return_kind in {"tuple_bytes_filename", "none"}:
        return
    operation = f"{endpoint.http_method.upper()} {endpoint.path}"
    if endpoint.response_model is None:
        raise SystemExit(
            f"No response schema for {operation}; "
            "SDK endpoints require response schemas or an explicit generator override"
        )
    if endpoint.response_model != inferred_response_model:
        override = f"Override of {operation} returns {endpoint.response_model}"
        if endpoint.response_model not in schemas:
            raise SystemExit(f"{override}, which is not in the OpenAPI document")
        inferred_schema = schemas.get(inferred_response_model or "", {})
        members = [
            member.get("$ref", "").removeprefix(SCHEMA_REF_PREFIX)
            for member in inferred_schema.get("anyOf", []) + inferred_schema.get("oneOf", [])
        ]
        if endpoint.response_model not in members:
            raise SystemExit(
                f"{override}, which is not a member of its response {inferred_response_model}"
            )
    if {"anyOf", "oneOf"} & schemas.get(endpoint.response_model, {}).keys():
        raise SystemExit(
            f"Response of {operation} is the union {endpoint.response_model}; SDK endpoints "
            "validate with model_validate, so pick the member to return with an explicit "
            "generator override"
        )


def request_schema(operation: dict[str, Any]) -> dict[str, Any] | None:
    request_body = operation.get("requestBody") or {}
    media = first_media(request_body.get("content") or {})
    return media.get("schema")


def response_schema(operation: dict[str, Any]) -> dict[str, Any] | None:
    responses = operation.get("responses") or {}
    for status in ("200", "201", "202", "204", "default"):
        if status == "204" and status in responses:
            return None
        response = responses.get(status)
        if not response:
            continue
        media = first_media(response.get("content") or {})
        schema = media.get("schema")
        if schema:
            return schema
    return None


def first_media(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {}
    return content.get("application/json") or next(iter(content.values()), {})


def has_multipart_body(operation: dict[str, Any]) -> bool:
    request_body = operation.get("requestBody") or {}
    return "multipart/form-data" in (request_body.get("content") or {})


def schema_ref_name(schema: dict[str, Any] | None) -> str | None:
    if not schema:
        return None
    if ref := schema.get("$ref"):
        return ref.rsplit("/", 1)[-1]
    if items := schema.get("items"):
        return schema_ref_name(items)
    return None


def schema_python_type(schema: dict[str, Any], schemas: JsonObject) -> str:
    if ref := schema.get("$ref"):
        return schema_python_type(schemas[ref.removeprefix(SCHEMA_REF_PREFIX)], schemas)
    variants = [variant for variant in schema.get("anyOf", []) if variant.get("type") != "null"]
    if len(variants) == 1:
        return schema_python_type(variants[0], schemas)
    if schema.get("type") == "integer":
        return "int"
    if schema.get("type") == "number":
        return "float"
    if schema.get("type") == "boolean":
        return "bool"
    return "str"


def infer_resource(path: str, operation: dict[str, Any]) -> str:
    tags = operation.get("tags") or []
    if tags:
        return to_snake(tags[0])
    static_parts = [part for part in path.strip("/").split("/") if not part.startswith("{")]
    return to_snake(static_parts[-1] if static_parts else "root")


def infer_function_name(method: str, path: str, resource: str, operation: dict[str, Any]) -> str:
    if operation_id := operation.get("operationId"):
        return to_snake(operation_id)

    if path.endswith("/bulk"):
        prefix = "create" if method == "post" else "update"
        return f"{prefix}_{resource}_bulk"
    if method == "get" and path.endswith(f"/{resource.replace('_', '-')}"):
        return f"list_{resource}"
    if method == "get":
        return f"get_{singular(resource)}"
    if method == "post":
        return f"create_{singular(resource)}"
    if method in {"put", "patch"}:
        return f"update_{singular(resource)}"
    return f"{method}_{resource}"


def infer_public_method_name(
    function_name: str, resource: str, method: str, path: str, body_kind: BodyKind
) -> str:
    if path.endswith(f"/{resource.replace('_', '-')}"):
        if method == "get":
            return "list"
        if method == "post" and body_kind == "root_list":
            return "create_bulk"
        if method == "post":
            return "create"

    if path.endswith("/bulk") and body_kind == "root_list":
        if method == "post":
            return "create_bulk"
        if method == "put":
            return "update_bulk"

    singular_resource = singular(resource)
    method_names = (
        (f"get_{singular_resource}", "get"),
        (f"update_{singular_resource}", "update"),
    )
    for expected, public in method_names:
        if function_name == expected:
            return public
    return function_name
