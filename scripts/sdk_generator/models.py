from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Version = Literal["v2"]
HTTPMethod = Literal["get", "post", "put", "patch", "delete"]
ParamLocation = Literal["path", "query"]
BodyKind = Literal["none", "model", "root_list", "multipart"]
ReturnKind = Literal["model", "tuple_bytes_filename", "none"]


class EndpointParam(BaseModel):
    name: str
    location: ParamLocation
    python_name: str
    python_type: str
    required: bool = True


class EndpointOverride(BaseModel):
    model_config = ConfigDict(protected_namespaces=("model_validate",))

    resource: str | None = None
    function_name: str | None = None
    public_method_name: str | None = None
    request_model: str | None = None
    response_model: str | None = None
    body_kind: BodyKind | None = None
    return_kind: ReturnKind | None = None
    model_dump_expr: str | None = None
    filename_expr: str | None = None


class SurfacePins(BaseModel):
    model_config = ConfigDict(frozen=True)

    kept_schemas: dict[str, dict[str, Any]] = Field(default_factory=dict)
    const_defaults: frozenset[tuple[str, str]] = frozenset()
    required: frozenset[tuple[str, str]] = frozenset()
    substitutes: dict[str, str] = Field(default_factory=dict)
    widened: dict[tuple[str, str], tuple[str, str]] = Field(default_factory=dict)
    integers: frozenset[tuple[str, str]] = frozenset()


class Endpoint(BaseModel):
    model_config = ConfigDict(protected_namespaces=("model_validate",))

    version: Version
    resource: str
    function_name: str
    public_method_name: str
    http_method: HTTPMethod
    path: str
    path_params: list[EndpointParam] = Field(default_factory=list)
    query_params: list[EndpointParam] = Field(default_factory=list)
    request_model: str | None = None
    response_model: str | None = None
    body_kind: BodyKind = "none"
    return_kind: ReturnKind = "model"
    model_dump_expr: str | None = None
    filename_expr: str | None = None
    pagination_items_field: str | None = None
    pagination_item_model: str | None = None
