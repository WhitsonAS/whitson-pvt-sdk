import json
import re
import sys
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from types import ModuleType
from typing import Any, get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sdk_generator.generate import detect_collisions, generate_model_file
from sdk_generator.models import (
    Endpoint,
    EndpointParam,
    SurfacePins,
)
from sdk_generator.naming import singular, to_snake
from sdk_generator.openapi import (
    _validate_operation,
    apply_override,
    infer_endpoint,
    infer_function_name,
    infer_public_method_name,
    infer_resource,
    load_openapi,
    normalize_schema_titles,
    parse_endpoints,
    parse_params,
    pin_surface,
    schema_ref_name,
)
from sdk_generator.render import (
    format_python,
    render_endpoint,
    render_module,
    render_resources,
)


def generate_models_source(tmp_path, schemas):
    target = tmp_path / "models.py"
    generate_model_file(
        "v2",
        {
            "openapi": "3.1.0",
            "info": {"title": "test", "version": "1"},
            "paths": {},
            "components": {"schemas": schemas},
        },
        target,
        reuse_model=False,
        collapse_reuse_models=False,
    )
    return target.read_text()


def import_generated_models(tmp_path, schemas) -> ModuleType:
    target = tmp_path / "models.py"
    generate_model_file(
        "v2",
        {
            "openapi": "3.1.0",
            "info": {"title": "test", "version": "1"},
            "paths": {},
            "components": {"schemas": schemas},
        },
        target,
        reuse_model=False,
        collapse_reuse_models=False,
    )
    module_name = f"generated_models_{uuid4().hex}"
    spec = spec_from_file_location(module_name, target)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# ── naming ──


@pytest.mark.parametrize(
    "input_val,expected",
    [
        ("regions", "regions"),
        ("calculations", "calculations"),
        ("ExternalV2Regions", "external_v2_regions"),
        ("GetRegion", "get_region"),
        ("black-oil-tables", "black_oil_tables"),
    ],
)
def test_to_snake(input_val, expected):
    assert to_snake(input_val) == expected


def test_singular():
    assert singular("regions") == "region"
    assert singular("wells") == "well"
    assert singular("samples") == "sample"
    assert singular("properties") == "property"


# ── param parsing ──


def test_parse_params_path_and_query():
    raw = [
        {"name": "region_id", "in": "path", "required": True, "schema": {"type": "integer"}},
        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
    ]
    params = parse_params(raw, {})
    assert len(params) == 3
    assert params[0].python_name == "region_id"
    assert params[0].location == "path"
    assert params[0].python_type == "int"
    assert params[0].required is True
    assert params[1].python_name == "cursor"
    assert params[1].required is False
    assert params[2].python_name == "limit"
    assert params[2].python_type == "int"


def test_parse_params_skips_ref():
    raw = [{"$ref": "#/components/parameters/Foo"}]
    assert parse_params(raw, {}) == []


def test_parse_params_resolves_schema_refs_in_nullable_params():
    raw = [
        {
            "name": "basin_id",
            "in": "query",
            "schema": {"anyOf": [{"$ref": "#/components/schemas/Id"}, {"type": "null"}]},
        },
        {
            "name": "name",
            "in": "query",
            "schema": {"anyOf": [{"$ref": "#/components/schemas/Name"}, {"type": "null"}]},
        },
    ]
    schemas = {"Id": {"type": "integer", "exclusiveMinimum": 0}, "Name": {"type": "string"}}

    assert [param.python_type for param in parse_params(raw, schemas)] == ["int", "str"]


# ── schema ref ──


def test_schema_ref_name_from_ref():
    assert schema_ref_name({"$ref": "#/components/schemas/GetRegionModel"}) == "GetRegionModel"


def test_schema_ref_name_array_items():
    schema = {"type": "array", "items": {"$ref": "#/components/schemas/CreateSampleListModel"}}
    assert schema_ref_name(schema) == "CreateSampleListModel"


def test_schema_ref_name_none():
    assert schema_ref_name(None) is None
    assert schema_ref_name({}) is None


def test_normalize_schema_titles_renames_components_and_refs():
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "test", "version": "1"},
        "paths": {
            "/calculations/flash": {
                "post": {
                    "operationId": "run_flash",
                    "tags": ["calculations"],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": (
                                        "#/components/schemas/ExternalFlashCalculationInputModel"
                                    )
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": (
                                            "#/components/schemas/"
                                            "ExternalFlashCalculationResponseModel"
                                        )
                                    }
                                }
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "ExternalFlashCalculationInputModel": {
                    "type": "object",
                    "title": "Flash Calculation Input Model",
                    "properties": {
                        "sample": {"$ref": "#/components/schemas/ExternalCreateSampleModel"}
                    },
                },
                "ExternalFlashCalculationResponseModel": {
                    "type": "object",
                    "title": "Flash Calculation Response Model",
                },
                "CreateSampleModel": {
                    "type": "object",
                    "title": "CreateSampleModel",
                    "properties": {"name": {"type": "string"}},
                },
                "ExternalCreateSampleModel": {
                    "type": "object",
                    "title": "CreateSampleModel",
                    "properties": {"name": {"type": "string"}},
                },
            }
        },
    }

    normalized = normalize_schema_titles(spec)
    schemas = normalized["components"]["schemas"]

    assert "ExternalFlashCalculationInputModel" not in schemas
    assert "FlashCalculationInputModel" in schemas
    assert "ExternalCreateSampleModel" not in schemas
    assert "CreateSampleModel" in schemas
    assert (
        normalized["paths"]["/calculations/flash"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["$ref"]
        == "#/components/schemas/FlashCalculationInputModel"
    )
    assert (
        schemas["FlashCalculationInputModel"]["properties"]["sample"]["$ref"]
        == "#/components/schemas/CreateSampleModel"
    )
    assert "ExternalFlashCalculationInputModel" in spec["components"]["schemas"]


def test_load_openapi_normalizes_schema_titles(tmp_path):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "test", "version": "1"},
        "paths": {},
        "components": {
            "schemas": {
                "ExternalFlashCalculationInputModel": {
                    "type": "object",
                    "title": "Flash Calculation Input Model",
                }
            }
        },
    }
    openapi_path = tmp_path / "openapi.json"
    openapi_path.write_text(json.dumps(spec))

    normalized = load_openapi("v2", openapi_path, "http://localhost:4000/external")

    assert "ExternalFlashCalculationInputModel" not in normalized["components"]["schemas"]
    assert "FlashCalculationInputModel" in normalized["components"]["schemas"]


def test_parse_endpoints_uses_normalized_schema_titles():
    spec = normalize_schema_titles(
        {
            "paths": {
                "/calculations/flash": {
                    "post": {
                        "operationId": "run_flash",
                        "tags": ["calculations"],
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": (
                                            "#/components/schemas/"
                                            "ExternalFlashCalculationInputModel"
                                        )
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "$ref": (
                                                "#/components/schemas/"
                                                "ExternalFlashCalculationResponseModel"
                                            )
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            },
            "components": {
                "schemas": {
                    "ExternalFlashCalculationInputModel": {
                        "type": "object",
                        "title": "Flash Calculation Input Model",
                    },
                    "ExternalFlashCalculationResponseModel": {
                        "type": "object",
                        "title": "Flash Calculation Response Model",
                    },
                }
            },
        }
    )

    endpoints = parse_endpoints("v2", spec)

    assert endpoints[0].request_model == "FlashCalculationInputModel"
    assert endpoints[0].response_model == "FlashCalculationResponseModel"


# ── model generation ──


def test_generate_model_file_emits_type_alias_for_named_enum(tmp_path):
    source = generate_models_source(
        tmp_path,
        {
            "GorUnit": {"type": "string", "enum": ["Sm3/Sm3", "Sm3/m3"], "title": "GorUnit"},
            "SampleModel": {
                "type": "object",
                "properties": {
                    "initial_gor_unit": {"$ref": "#/components/schemas/GorUnit"},
                    "separator_gor_unit": {"$ref": "#/components/schemas/GorUnit"},
                },
            },
        },
    )

    assert 'GorUnit = TypeAliasType("GorUnit", Literal["Sm3/Sm3", "Sm3/m3"])' in source
    assert "initial_gor_unit: GorUnit | None = None" in source
    assert "separator_gor_unit: GorUnit | None = None" in source


def test_generated_constrained_scalar_alias_validates_model_fields(tmp_path):
    schemas = {
        "MassAmount": {"type": "number", "minimum": 0.0, "title": "MassAmount"},
        "CompositionModel": {
            "type": "object",
            "properties": {"mass_amount": {"$ref": "#/components/schemas/MassAmount"}},
        },
    }
    source = generate_models_source(
        tmp_path,
        schemas,
    )

    assert 'MassAmount = TypeAliasType("MassAmount", Annotated[float, Field(ge=0.0)])' in source
    assert "mass_amount: MassAmount | None = None" in source
    module = import_generated_models(
        tmp_path,
        schemas,
    )

    assert module.CompositionModel(mass_amount=1.0).mass_amount == 1.0
    with pytest.raises(ValidationError):
        module.CompositionModel(mass_amount=-1.0)


def test_generated_array_root_model_accepts_root_and_exposes_root(tmp_path):
    schemas = {
        "CreateSampleModel": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
        "CreateSampleListModel": {
            "type": "array",
            "items": {"$ref": "#/components/schemas/CreateSampleModel"},
            "title": "CreateSampleListModel",
        },
    }
    source = generate_models_source(tmp_path, schemas)

    assert "class CreateSampleListModel(RootModel[list[CreateSampleModel]]):" in source
    assert 'CreateSampleListModel = TypeAliasType("CreateSampleListModel"' not in source
    module = import_generated_models(tmp_path, schemas)

    sample = module.CreateSampleModel(name="S1")
    data = module.CreateSampleListModel(root=[sample])
    assert data.root == [sample]
    assert data.model_dump() == [{"name": "S1"}]


# ── surface pins ──

IMPORT_PAYLOAD_SCHEMAS: dict[str, Any] = {
    "SampleImportPayloadModel": {
        "type": "object",
        "additionalProperties": True,
        "required": ["entity_type"],
        "properties": {
            "entity_type": {"const": "sample", "type": "string"},
            "name": {"type": "string"},
        },
    }
}
WELL_SCHEMAS: dict[str, Any] = {
    "GetWellModel": {
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "integer"},
            "samples": {"type": "array", "items": {"type": "string"}},
        },
    }
}
EXPERIMENT_SCHEMAS: dict[str, Any] = {
    "CCEExperimentModel": {
        "type": "object",
        "required": ["name", "type"],
        "properties": {"name": {"type": "string"}, "type": {"const": "CCE", "type": "string"}},
    },
    "GetCCEExperimentModel": {
        "type": "object",
        "required": ["is_primary", "name", "type"],
        "properties": {
            "is_primary": {"type": "boolean"},
            "name": {"type": "string"},
            "type": {"const": "CCE", "type": "string"},
        },
    },
    "GetSampleModel": {
        "type": "object",
        "properties": {
            "experiments": {
                "type": "array",
                "items": {
                    "discriminator": {
                        "mapping": {"CCE": "#/components/schemas/GetCCEExperimentModel"},
                        "propertyName": "type",
                    },
                    "oneOf": [{"$ref": "#/components/schemas/GetCCEExperimentModel"}],
                },
            }
        },
    },
}


def pinned_schemas(schemas: dict, pins: SurfacePins) -> dict:
    return pin_surface({"components": {"schemas": schemas}}, pins)["components"]["schemas"]


def test_pin_surface_keeps_a_schema_the_document_dropped(tmp_path):
    pins = SurfacePins(
        kept_schemas={"GasFvfUnit": {"enum": ["m3/Sm3", "bbl/scf"], "type": "string"}}
    )

    module = import_generated_models(tmp_path, pinned_schemas(WELL_SCHEMAS, pins))

    assert get_args(module.GasFvfUnit.__value__) == ("m3/Sm3", "bbl/scf")


def test_pin_surface_refuses_a_kept_schema_the_document_has_again():
    pins = SurfacePins(kept_schemas={"GetWellModel": {"type": "object"}})

    with pytest.raises(SystemExit, match="Kept schema GetWellModel is in the OpenAPI document"):
        pinned_schemas(WELL_SCHEMAS, pins)


def test_pin_surface_gives_a_required_const_its_value_as_default(tmp_path):
    pins = SurfacePins(const_defaults=frozenset({("SampleImportPayloadModel", "entity_type")}))

    module = import_generated_models(tmp_path, pinned_schemas(IMPORT_PAYLOAD_SCHEMAS, pins))

    assert module.SampleImportPayloadModel(name="S1").entity_type == "sample"


def test_pin_surface_refuses_a_const_default_the_document_has_already():
    schemas = deepcopy(IMPORT_PAYLOAD_SCHEMAS)
    schemas["SampleImportPayloadModel"]["properties"]["entity_type"]["default"] = "sample"
    pins = SurfacePins(const_defaults=frozenset({("SampleImportPayloadModel", "entity_type")}))

    with pytest.raises(SystemExit, match="SampleImportPayloadModel.entity_type is no longer"):
        pinned_schemas(schemas, pins)


def test_pin_surface_requires_a_property_the_document_made_optional(tmp_path):
    pins = SurfacePins(required=frozenset({("GetWellModel", "samples")}))

    module = import_generated_models(tmp_path, pinned_schemas(WELL_SCHEMAS, pins))

    assert module.GetWellModel(id=1, samples=["S1"]).samples == ["S1"]
    with pytest.raises(ValidationError, match="samples"):
        module.GetWellModel(id=1)


def test_pin_surface_refuses_to_require_a_property_the_document_requires():
    schemas = deepcopy(WELL_SCHEMAS)
    schemas["GetWellModel"]["required"] = ["id", "samples"]
    pins = SurfacePins(required=frozenset({("GetWellModel", "samples")}))

    with pytest.raises(SystemExit, match="GetWellModel.samples is no longer an optional property"):
        pinned_schemas(schemas, pins)


def test_pin_surface_reads_an_extending_schema_as_the_schema_it_extends(tmp_path):
    pins = SurfacePins(substitutes={"GetCCEExperimentModel": "CCEExperimentModel"})

    schemas = pinned_schemas(EXPERIMENT_SCHEMAS, pins)

    assert "GetCCEExperimentModel" not in schemas
    assert schemas["GetSampleModel"]["properties"]["experiments"]["items"] == {
        "discriminator": {
            "mapping": {"CCE": "#/components/schemas/CCEExperimentModel"},
            "propertyName": "type",
        },
        "oneOf": [{"$ref": "#/components/schemas/CCEExperimentModel"}],
    }
    module = import_generated_models(tmp_path, schemas)
    sample = module.GetSampleModel.model_validate(
        {"experiments": [{"type": "CCE", "name": "C1", "is_primary": True}]}
    )
    assert type(sample.experiments[0]) is module.CCEExperimentModel
    assert sample.experiments[0].name == "C1"


@pytest.mark.parametrize(
    "change",
    [
        lambda schema: schema["properties"].update(name={"type": "integer"}),
        lambda schema: schema["required"].remove("name"),
    ],
    ids=["property differs", "property not required"],
)
def test_pin_surface_refuses_a_substitute_the_schema_no_longer_extends(change):
    schemas = deepcopy(EXPERIMENT_SCHEMAS)
    change(schemas["GetCCEExperimentModel"])
    pins = SurfacePins(substitutes={"GetCCEExperimentModel": "CCEExperimentModel"})

    with pytest.raises(
        SystemExit, match="GetCCEExperimentModel no longer extends CCEExperimentModel"
    ):
        pinned_schemas(schemas, pins)


UNIT_SCHEMAS: dict[str, Any] = {
    "FvfUnit": {"enum": ["m3/Sm3", "bbl/STB"], "type": "string"},
    "GasFvfUnit": {"enum": ["m3/Sm3", "bbl/scf"], "type": "string"},
    "ContactModel": {
        "type": "object",
        "properties": {"unit": {"$ref": "#/components/schemas/FvfUnit", "default": "m3/Sm3"}},
    },
}
WIDENED_UNIT = SurfacePins(widened={("ContactModel", "unit"): ("FvfUnit", "GasFvfUnit")})


def test_pin_surface_widens_a_property_to_also_accept_a_kept_schema(tmp_path):
    module = import_generated_models(tmp_path, pinned_schemas(UNIT_SCHEMAS, WIDENED_UNIT))

    assert module.ContactModel().unit == "m3/Sm3"
    assert [module.ContactModel(unit=unit).unit for unit in ("bbl/STB", "bbl/scf")] == [
        "bbl/STB",
        "bbl/scf",
    ]


def test_pin_surface_refuses_to_widen_a_property_whose_type_changed():
    schemas = deepcopy(UNIT_SCHEMAS)
    schemas["ContactModel"]["properties"]["unit"]["$ref"] = "#/components/schemas/GasFvfUnit"

    with pytest.raises(SystemExit, match=re.escape("ContactModel.unit")):
        pinned_schemas(schemas, WIDENED_UNIT)


NUMBER_ID_SCHEMAS: dict[str, Any] = {
    "GetWellModel": {
        "type": "object",
        "properties": {"basin_id": {"anyOf": [{"type": "number"}, {"type": "null"}]}},
    }
}
INTEGER_BASIN_ID = SurfacePins(integers=frozenset({("GetWellModel", "basin_id")}))


def test_pin_surface_reads_a_number_property_as_an_integer(tmp_path):
    module = import_generated_models(tmp_path, pinned_schemas(NUMBER_ID_SCHEMAS, INTEGER_BASIN_ID))

    read = [
        module.GetWellModel.model_validate({"basin_id": 3.0}).basin_id,
        module.GetWellModel().basin_id,
    ]
    assert [(type(value), value) for value in read] == [(int, 3), (type(None), None)]


@pytest.mark.parametrize(
    "basin_id",
    [{"anyOf": [{"type": "integer"}, {"type": "null"}]}, {"type": "number"}],
    ids=["integer", "not nullable"],
)
def test_pin_surface_refuses_to_read_as_an_integer_a_property_no_longer_number_or_null(basin_id):
    schemas = deepcopy(NUMBER_ID_SCHEMAS)
    schemas["GetWellModel"]["properties"]["basin_id"] = basin_id

    with pytest.raises(SystemExit, match=re.escape("GetWellModel.basin_id")):
        pinned_schemas(schemas, INTEGER_BASIN_ID)


@pytest.mark.parametrize(
    "schemas,pins,named",
    [
        (
            {},
            SurfacePins(const_defaults=frozenset({("SampleImportPayloadModel", "entity_type")})),
            "SampleImportPayloadModel.entity_type",
        ),
        (
            {"SampleImportPayloadModel": {"type": "object", "properties": {}}},
            SurfacePins(const_defaults=frozenset({("SampleImportPayloadModel", "entity_type")})),
            "SampleImportPayloadModel.entity_type",
        ),
        (
            {},
            SurfacePins(required=frozenset({("GetWellModel", "samples")})),
            "GetWellModel.samples",
        ),
        (
            {"GetWellModel": {"type": "object"}},
            SurfacePins(required=frozenset({("GetWellModel", "samples")})),
            "GetWellModel.samples",
        ),
        (
            {"CCEExperimentModel": EXPERIMENT_SCHEMAS["CCEExperimentModel"]},
            SurfacePins(substitutes={"GetCCEExperimentModel": "CCEExperimentModel"}),
            "GetCCEExperimentModel",
        ),
        (
            {"GetCCEExperimentModel": EXPERIMENT_SCHEMAS["GetCCEExperimentModel"]},
            SurfacePins(substitutes={"GetCCEExperimentModel": "CCEExperimentModel"}),
            "GetCCEExperimentModel",
        ),
        (
            {"FvfUnit": UNIT_SCHEMAS["FvfUnit"], "GasFvfUnit": UNIT_SCHEMAS["GasFvfUnit"]},
            WIDENED_UNIT,
            "ContactModel.unit",
        ),
        (
            {"FvfUnit": UNIT_SCHEMAS["FvfUnit"], "ContactModel": UNIT_SCHEMAS["ContactModel"]},
            WIDENED_UNIT,
            "ContactModel.unit",
        ),
        ({}, INTEGER_BASIN_ID, "GetWellModel.basin_id"),
        ({"GetWellModel": {"type": "object"}}, INTEGER_BASIN_ID, "GetWellModel.basin_id"),
    ],
    ids=[
        "const schema missing",
        "const property missing",
        "required schema missing",
        "required property missing",
        "substituted schema missing",
        "substitute missing",
        "widened property missing",
        "widening type missing",
        "integer schema missing",
        "integer property missing",
    ],
)
def test_pin_surface_refuses_a_pin_whose_schema_or_property_is_gone(schemas, pins, named):
    with pytest.raises(SystemExit, match=re.escape(named)):
        pinned_schemas(schemas, pins)


# ── resource inference ──


def test_infer_resource_from_tags():
    assert infer_resource("/any/path", {"tags": ["regions"]}) == "regions"


def test_infer_resource_from_path():
    assert infer_resource("/black-oil-tables/{id}", {}) == "black_oil_tables"


# ── function name inference ──


def test_infer_function_name_from_operation_id():
    op = {"operationId": "list_regions"}
    assert infer_function_name("get", "/regions", "regions", op) == "list_regions"


def test_infer_function_name_fallback_list():
    assert infer_function_name("get", "/regions", "regions", {}) == "list_regions"


def test_infer_function_name_fallback_get():
    assert infer_function_name("get", "/regions/{id}", "regions", {}) == "get_region"


def test_infer_function_name_fallback_create():
    assert infer_function_name("post", "/regions", "regions", {}) == "create_region"


def test_infer_function_name_fallback_update():
    assert infer_function_name("put", "/regions/{id}", "regions", {}) == "update_region"


def test_infer_function_name_fallback_post_bulk():
    assert infer_function_name("post", "/samples/bulk", "samples", {}) == "create_samples_bulk"


def test_infer_function_name_fallback_put_bulk():
    assert infer_function_name("put", "/wells/bulk", "wells", {}) == "update_wells_bulk"


# ── public method name ──


def test_infer_public_method_name_standard():
    assert infer_public_method_name("list_regions", "regions", "get", "/regions", "none") == "list"
    assert (
        infer_public_method_name("get_region", "regions", "get", "/regions/{id}", "none") == "get"
    )
    assert (
        infer_public_method_name("create_region", "regions", "post", "/regions", "model")
        == "create"
    )
    assert (
        infer_public_method_name("update_region", "regions", "put", "/regions/{id}", "model")
        == "update"
    )
    assert (
        infer_public_method_name("create_samples", "samples", "post", "/samples/bulk", "root_list")
        == "create_bulk"
    )
    assert (
        infer_public_method_name("update_wells", "wells", "put", "/wells/bulk", "root_list")
        == "update_bulk"
    )


def test_infer_public_method_name_nested_list():
    assert (
        infer_public_method_name(
            "list_wells_info", "wells", "get", "/regions/{region_id}/wells", "none"
        )
        == "list"
    )


def test_infer_public_method_name_non_standard():
    assert (
        infer_public_method_name(
            "run_flash", "calculations", "post", "/calculations/flash", "model"
        )
        == "run_flash"
    )


# ── endpoint inference ──


def test_infer_endpoint_simple_get():
    ep = infer_endpoint(
        "v2", "get", "/regions", {"operationId": "list_regions", "responses": {"200": {}}}, [], {}
    )
    assert ep.function_name == "list_regions"
    assert ep.public_method_name == "list"
    assert ep.resource == "regions"
    assert ep.body_kind == "none"


def test_infer_endpoint_post_with_body():
    op = {
        "operationId": "create_region",
        "requestBody": {
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/CreateRegionModel"}}
            }
        },
        "responses": {
            "201": {
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/GetRegionModel"}}
                }
            }
        },
    }
    ep = infer_endpoint("v2", "post", "/regions", op, [], {})
    assert ep.request_model == "CreateRegionModel"
    assert ep.response_model == "GetRegionModel"
    assert ep.body_kind == "model"


def test_infer_endpoint_post_list_model():
    op = {
        "operationId": "create_samples",
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/CreateSampleListModel"}
                }
            }
        },
        "responses": {
            "201": {
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/GetSampleListModel"}
                    }
                }
            }
        },
    }
    ep = infer_endpoint("v2", "post", "/samples/bulk", op, [], {})
    assert ep.function_name == "create_samples"
    assert ep.public_method_name == "create_bulk"
    assert ep.body_kind == "root_list"


# ── overrides ──


def test_override_reports_export():
    ep = Endpoint(
        version="v2",
        resource="reports",
        function_name="get_report_export",
        public_method_name="get_report_export",
        http_method="get",
        path="/reports/{report_id}/export",
        path_params=[
            EndpointParam(
                name="report_id", location="path", python_name="report_id", python_type="int"
            ),
        ],
    )
    result = apply_override(ep)
    assert result.function_name == "export_report"
    assert result.public_method_name == "export"
    assert result.return_kind == "tuple_bytes_filename"


def test_override_wells_create_excludes_samples():
    ep = Endpoint(
        version="v2",
        resource="wells",
        function_name="create_well",
        public_method_name="create",
        http_method="post",
        path="/wells",
        request_model="CreateWellModel",
        body_kind="model",
    )
    result = apply_override(ep)
    assert 'exclude={"samples"}' in (result.model_dump_expr or "")


# ── collision detection ──


def test_detect_collisions_ok():
    endpoints = [
        Endpoint(
            version="v2",
            resource="r",
            function_name="list_r",
            public_method_name="list",
            http_method="get",
            path="/r",
        ),
    ]
    detect_collisions(endpoints)


def test_detect_collisions_function_name():
    endpoints = [
        Endpoint(
            version="v2",
            resource="r",
            function_name="foo",
            public_method_name="list",
            http_method="get",
            path="/r",
        ),
        Endpoint(
            version="v2",
            resource="r",
            function_name="foo",
            public_method_name="list2",
            http_method="post",
            path="/r",
        ),
    ]
    with pytest.raises(SystemExit, match="duplicate function_name"):
        detect_collisions(endpoints)


def test_detect_collisions_public_method():
    endpoints = [
        Endpoint(
            version="v2",
            resource="r",
            function_name="foo",
            public_method_name="bar",
            http_method="get",
            path="/r",
        ),
        Endpoint(
            version="v2",
            resource="r",
            function_name="baz",
            public_method_name="bar",
            http_method="post",
            path="/r2",
        ),
    ]
    with pytest.raises(SystemExit, match="duplicate public method"):
        detect_collisions(endpoints)


# ── validation ──


def test_validate_operation_ok():
    _validate_operation("get", "/regions", {"responses": {"200": {}}})


def test_validate_operation_no_response():
    with pytest.raises(SystemExit):
        _validate_operation("get", "/regions", {"responses": {}})


def test_validate_operation_ref():
    with pytest.raises(SystemExit):
        _validate_operation("get", "/regions", {"$ref": "#/paths/foo"})


def test_parse_endpoints_rejects_missing_response_schema():
    spec = {
        "paths": {
            "/widgets": {
                "get": {
                    "operationId": "list_widgets",
                    "tags": ["widgets"],
                    "responses": {"200": {}},
                }
            }
        }
    }

    with pytest.raises(SystemExit, match="No response schema for GET /widgets"):
        parse_endpoints("v2", spec)


def updated_region_spec() -> dict:
    return {
        "paths": {
            "/regions/{region_id}": {
                "put": {
                    "operationId": "update_region",
                    "tags": ["regions"],
                    "parameters": [
                        {
                            "name": "region_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/UpdatedRegionModel"}
                                }
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "UpdatedRegionModel": {
                    "anyOf": [
                        {"$ref": "#/components/schemas/RegionIdModel"},
                        {"$ref": "#/components/schemas/GetRegionModel"},
                    ]
                },
                "RegionIdModel": {"type": "object", "properties": {"id": {"type": "integer"}}},
                "GetRegionModel": {"type": "object", "properties": {"id": {"type": "integer"}}},
            }
        },
    }


def test_parse_endpoints_rejects_union_response_without_override():
    spec = updated_region_spec()
    spec["paths"]["/widgets/{region_id}"] = spec["paths"].pop("/regions/{region_id}")

    with pytest.raises(
        SystemExit, match="PUT /widgets/{region_id} is the union UpdatedRegionModel"
    ):
        parse_endpoints("v2", spec)


def test_parse_endpoints_returns_full_model_of_update_answered_by_union():
    [endpoint] = parse_endpoints("v2", updated_region_spec())

    assert endpoint.public_method_name == "update"
    assert endpoint.response_model == "GetRegionModel"


@pytest.mark.parametrize(
    "change",
    [
        lambda schemas: schemas.pop("GetRegionModel"),
        lambda schemas: schemas["UpdatedRegionModel"]["anyOf"].pop(),
    ],
    ids=["model missing", "model not in the union"],
)
def test_parse_endpoints_refuses_an_override_response_the_document_does_not_answer_with(change):
    spec = updated_region_spec()
    change(spec["components"]["schemas"])

    with pytest.raises(SystemExit, match=re.escape("PUT /regions/{region_id}")):
        parse_endpoints("v2", spec)


def test_parse_endpoints_allows_bytes_override_without_response_schema():
    spec = {
        "paths": {
            "/reports/{report_id}/export": {
                "get": {
                    "operationId": "get_report_export",
                    "tags": ["reports"],
                    "parameters": [
                        {
                            "name": "report_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {}},
                }
            }
        }
    }

    endpoints = parse_endpoints("v2", spec)

    assert endpoints[0].return_kind == "tuple_bytes_filename"
    assert endpoints[0].response_model is None


# ── rendering ──


def test_render_endpoint_strips_extra_newlines():
    ep = Endpoint(
        version="v2",
        resource="regions",
        function_name="get_region",
        public_method_name="get",
        http_method="get",
        path="/regions/{region_id}",
        path_params=[
            EndpointParam(
                name="region_id", location="path", python_name="region_id", python_type="int"
            ),
        ],
        response_model="GetRegionModel",
    )
    formatted = format_python(render_endpoint(ep))
    assert "def get_region" in formatted
    assert "model_validate" in formatted
    assert formatted.count("def get_region") == 1


def test_format_python_applies_ruff_fixes():
    formatted = format_python("import sys\nimport os\n\nprint(sys.version)\n")

    assert isinstance(formatted, str)
    assert "import os" not in formatted
    assert formatted.startswith("import sys\n")


def test_render_bytes_endpoint():
    ep = Endpoint(
        version="v2",
        resource="reports",
        function_name="export_report",
        public_method_name="export",
        http_method="get",
        path="/reports/{report_id}/export",
        path_params=[
            EndpointParam(
                name="report_id", location="path", python_name="report_id", python_type="int"
            ),
        ],
        return_kind="tuple_bytes_filename",
        filename_expr='f"report_{report_id}_export.zip"',
    )
    rendered = render_endpoint(ep)
    assert "get_bytes" in rendered
    assert "tuple[bytes, str]" in rendered


def test_render_module_imports():
    ep = Endpoint(
        version="v2",
        resource="regions",
        function_name="list_regions",
        public_method_name="list",
        http_method="get",
        path="/regions",
        query_params=[
            EndpointParam(
                name="cursor",
                location="query",
                python_name="cursor",
                python_type="str",
                required=False,
            ),
            EndpointParam(
                name="limit",
                location="query",
                python_name="limit",
                python_type="int",
                required=False,
            ),
        ],
        response_model="PaginatedRegionsModel",
    )
    rendered = render_module("v2", "regions", [ep])
    assert "from ...http import HTTPTransport" in rendered
    assert "from ...shared.models import PaginationParams" in rendered
    assert "from ...v2.models import" in rendered
    assert "PaginatedRegionsModel" in rendered


def test_render_resources_output():
    ep = Endpoint(
        version="v2",
        resource="regions",
        function_name="list_regions",
        public_method_name="list",
        http_method="get",
        path="/regions",
        response_model="RegionsListModel",
    )
    rendered = render_resources("v2", {"regions": [ep]})
    assert "class Regions:" in rendered
    assert "    _transport: HTTPTransport" in rendered
    assert "def list(self" in rendered


def test_render_resources_adds_pagination_helpers():
    ep = Endpoint(
        version="v2",
        resource="wells",
        function_name="list_wells_info",
        public_method_name="list",
        http_method="get",
        path="/regions/{region_id}/wells",
        path_params=[
            EndpointParam(
                name="region_id",
                location="path",
                python_name="region_id",
                python_type="int",
            )
        ],
        query_params=[
            EndpointParam(
                name="cursor",
                location="query",
                python_name="cursor",
                python_type="str",
                required=False,
            ),
            EndpointParam(
                name="limit",
                location="query",
                python_name="limit",
                python_type="int",
                required=False,
            ),
        ],
        response_model="PaginatedWellsModel",
        pagination_items_field="wells",
        pagination_item_model="GetWellSimpleModel",
    )

    rendered = render_resources("v2", {"wells": [ep]})

    assert "from collections.abc import Iterator" in rendered
    assert "GetWellSimpleModel" in rendered
    assert "from whitson_pvt_sdk.shared.pagination import Paginator" in rendered
    assert "def iterate(" in rendered
    assert 'Paginator.iterate(self.list, "wells"' in rendered
    assert "def list_all(" in rendered


# ── full parse ──


def test_parse_endpoints_basic():
    spec = {
        "paths": {
            "/regions": {
                "get": {
                    "operationId": "list_regions",
                    "tags": ["regions"],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/RegionsListModel"}
                                }
                            }
                        }
                    },
                }
            }
        }
    }
    endpoints = parse_endpoints("v2", spec)
    assert len(endpoints) == 1
    assert endpoints[0].function_name == "list_regions"


def test_parse_endpoints_infers_pagination_item_field_and_model():
    spec = {
        "components": {
            "schemas": {
                "PaginatedRegionsModel": {
                    "properties": {
                        "pagination": {"$ref": "#/components/schemas/PaginationMeta"},
                        "regions": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/GetRegionModel"},
                        },
                    }
                }
            }
        },
        "paths": {
            "/regions": {
                "get": {
                    "operationId": "list_regions",
                    "tags": ["regions"],
                    "parameters": [
                        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/PaginatedRegionsModel"}
                                }
                            }
                        }
                    },
                }
            }
        },
    }

    endpoints = parse_endpoints("v2", spec)

    assert endpoints[0].pagination_items_field == "regions"
    assert endpoints[0].pagination_item_model == "GetRegionModel"


def test_parse_endpoints_applies_overrides():
    spec = {
        "paths": {
            "/reports/{report_id}/export": {
                "get": {
                    "operationId": "export_report",
                    "tags": ["reports"],
                    "parameters": [
                        {
                            "name": "report_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {}},
                }
            }
        }
    }
    endpoints = parse_endpoints("v2", spec)
    assert endpoints[0].return_kind == "tuple_bytes_filename"
    assert endpoints[0].function_name == "export_report"


def test_parse_endpoints_excludes_authentication_resource():
    spec = {
        "paths": {
            "/auth/token": {
                "post": {
                    "operationId": "get_token",
                    "tags": ["authentication"],
                    "responses": {"200": {"content": {"application/json": {}}}},
                }
            }
        }
    }

    assert parse_endpoints("v2", spec) == []
