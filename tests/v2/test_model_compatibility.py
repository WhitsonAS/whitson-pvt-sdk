import json
import re
from typing import get_args, get_type_hints

import pytest
from pydantic import TypeAdapter, ValidationError
from typing_extensions import assert_type

from whitson_pvt_sdk.http import HTTPTransport
from whitson_pvt_sdk.v2.models import (
    CompositionImportPayloadModel,
    CreateWellModel,
    ExperimentImportPayloadModel,
    Experiments,
    FileImportPayloadModel,
    GasFvfUnit,
    GetBlackOilTableModel,
    GetFluidModelModel,
    GetProjectWithFluidModelsModel,
    GetSampleModel,
    GetSimpleFluidModelModel,
    GetWellModel,
    GetWellSimpleModel,
    MolarCompositionModel,
    MultiContactExperimentModel,
    ProjectSampleModel,
    ReportImportPayloadModel,
    SampleImportPayloadModel,
    TBPExperimentModel,
    UpdateSampleModel,
    UpdateWellItemModel,
    UpdateWellModel,
    UpdateWellsListModel,
    WellImportPayloadModel,
)
from whitson_pvt_sdk.v2.resources import Samples, Wells

BASE_URL = "https://dev.pvt.whitson.com/external/v2"
MULTI_CONTACT = {
    "type": "MultiContact",
    "name": "Contact",
    "direction": "Forward Contact",
    "pressure": 200.0,
    "pressure_unit": "bara",
    "temperature": 80.0,
    "temperature_unit": "C",
    "stages": [],
}
GEOLOGY_IDS = (
    "formation_id",
    "formation_zone_id",
    "field_id",
    "field_segment_id",
    "basin_id",
    "sub_basin_id",
)
WELL_JSON = {
    "id": 1,
    "samples": [],
    **{f"{name.removesuffix('_id')}_name": None for name in GEOLOGY_IDS},
}
WELL_REQUESTS = {
    "create": (
        "POST",
        "/wells",
        WELL_JSON,
        lambda ids: {"name": "W", "region_id": 1, **ids},
        lambda wells, body: wells.create(CreateWellModel.model_validate(body)),
    ),
    "update": (
        "PUT",
        "/wells/1",
        WELL_JSON,
        lambda ids: ids,
        lambda wells, body: wells.update(1, UpdateWellModel.model_validate(body)),
    ),
    "update_bulk": (
        "PUT",
        "/wells/bulk",
        {"wells": []},
        lambda ids: [{"id": 1, **ids}],
        lambda wells, body: wells.update_bulk(UpdateWellsListModel.model_validate(body)),
    ),
}


def test_experiments_still_names_the_experiments_a_sample_is_written_with():
    experiment = TypeAdapter(Experiments).validate_python(
        {"type": "TBP", "name": "TBP", "cuts": []}
    )

    assert type(experiment) is TBPExperimentModel
    assert UpdateSampleModel(experiments=[experiment]).experiments == [experiment]


def test_gas_fvf_unit_keeps_its_units():
    assert get_args(GasFvfUnit.__value__) == ("m3/Sm3", "bbl/scf")


@pytest.mark.parametrize("unit", ["m3/Sm3", "bbl/STB", "bbl/scf"])
def test_multi_contact_reads_every_gas_fvf_unit_a_deployment_stores(transport, httpx_mock, unit):
    httpx_mock.add_response(
        url=f"{BASE_URL}/samples/1",
        json={"id": 1, "name": "S1", "experiments": [{**MULTI_CONTACT, "fvf_gas_unit": unit}]},
    )

    sample = Samples(transport).get(1)

    assert sample.experiments is not None
    [contact] = sample.experiments
    assert isinstance(contact, MultiContactExperimentModel)
    assert contact.fvf_gas_unit == unit


def test_multi_contact_sends_the_gas_fvf_unit_of_1_4_0(transport, httpx_mock):
    httpx_mock.add_response(method="PUT", url=f"{BASE_URL}/samples/1", json={"id": 1, "name": "S1"})
    unit: GasFvfUnit = "bbl/scf"

    contact = MultiContactExperimentModel(
        type="MultiContact",
        name="Contact",
        direction="Forward Contact",
        pressure=200.0,
        pressure_unit="bara",
        temperature=80.0,
        temperature_unit="C",
        stages=[],
        fvf_gas_unit=unit,
    )

    Samples(transport).update(1, UpdateSampleModel(experiments=[contact]))

    [sent] = json.loads(httpx_mock.get_requests()[-1].content)["experiments"]
    assert sent["fvf_gas_unit"] == "bbl/scf"


@pytest.mark.parametrize(
    "model,field,annotation",
    [
        (GetBlackOilTableModel, "feed_composition", MolarCompositionModel),
        (GetBlackOilTableModel, "injection_composition", MolarCompositionModel | None),
        (GetFluidModelModel, "adjusted_compositions", list[MolarCompositionModel]),
        (GetProjectWithFluidModelsModel, "fluid_models", list[GetSimpleFluidModelModel]),
        (GetProjectWithFluidModelsModel, "samples", list[ProjectSampleModel]),
        (GetWellModel, "samples", list[GetSampleModel]),
    ],
)
def test_responses_require_the_fields_legacy_credentials_always_receive(model, field, annotation):
    assert model.model_fields[field].is_required()
    assert get_type_hints(model)[field] == annotation


@pytest.mark.parametrize(
    "model,entity_type",
    [
        (CompositionImportPayloadModel, "composition"),
        (ExperimentImportPayloadModel, "experiment"),
        (FileImportPayloadModel, "file"),
        (ReportImportPayloadModel, "report"),
        (SampleImportPayloadModel, "sample"),
        (WellImportPayloadModel, "well"),
    ],
)
def test_import_payloads_default_their_entity_type(model, entity_type):
    assert model().entity_type == entity_type


@pytest.mark.parametrize("operation", WELL_REQUESTS)
@pytest.mark.parametrize("geology_id", GEOLOGY_IDS)
def test_a_well_s_geology_id_read_as_3_0_is_sent_back_as_3(
    transport, httpx_mock, geology_id, operation
):
    method, path, answer, body, send = WELL_REQUESTS[operation]
    httpx_mock.add_response(url=f"{BASE_URL}/wells/1", json={**WELL_JSON, geology_id: 3.0})
    httpx_mock.add_response(method=method, url=f"{BASE_URL}{path}", json=answer)
    wells = Wells(transport)

    read = getattr(wells.get(1), geology_id)
    send(wells, body({geology_id: read}))

    assert (type(read), read) == (int, 3)
    assert (
        httpx_mock.get_requests()[-1].content
        == json.dumps(body({geology_id: 3}), separators=(",", ":"), sort_keys=True).encode()
    )


@pytest.mark.parametrize("operation", WELL_REQUESTS)
@pytest.mark.parametrize(
    "given,sent",
    [
        *(pytest.param({name: 3.0}, {name: 3}, id=f"{name}=3.0") for name in GEOLOGY_IDS),
        *(pytest.param({name: None}, {name: None}, id=f"{name}=None") for name in GEOLOGY_IDS),
        pytest.param({}, {}, id="omitted"),
    ],
)
def test_a_well_request_sends_exactly_the_geology_ids_it_is_given(
    transport, httpx_mock, given, sent, operation
):
    method, path, answer, body, send = WELL_REQUESTS[operation]
    httpx_mock.add_response(method=method, url=f"{BASE_URL}{path}", json=answer)

    send(Wells(transport), body(given))

    assert (
        httpx_mock.get_requests()[-1].content
        == json.dumps(body(sent), separators=(",", ":"), sort_keys=True).encode()
    )


@pytest.mark.parametrize("operation", WELL_REQUESTS)
@pytest.mark.parametrize("geology_id", GEOLOGY_IDS)
def test_a_well_request_refuses_a_fractional_geology_id_before_sending(
    credentials, base_url, httpx_mock, geology_id, operation
):
    *_, body, send = WELL_REQUESTS[operation]

    with pytest.raises(ValidationError, match=re.escape(geology_id)):
        send(Wells(HTTPTransport(credentials, base_url, version="v2")), body({geology_id: 3.5}))

    assert httpx_mock.get_requests() == []


def test_a_well_s_geology_ids_are_typed_as_integers_on_reads_and_requests():
    for model in (
        GetWellModel,
        GetWellSimpleModel,
        CreateWellModel,
        UpdateWellModel,
        UpdateWellItemModel,
    ):
        well = model.model_construct()
        assert_type(well.formation_id, int | None)
        assert_type(well.formation_zone_id, int | None)
        assert_type(well.field_id, int | None)
        assert_type(well.field_segment_id, int | None)
        assert_type(well.basin_id, int | None)
        assert_type(well.sub_basin_id, int | None)
