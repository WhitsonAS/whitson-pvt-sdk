import json
from typing import get_args, get_type_hints

import pytest
from pydantic import TypeAdapter

from whitson_pvt_sdk.v2.models import (
    CompositionImportPayloadModel,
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
    MolarCompositionModel,
    MultiContactExperimentModel,
    ProjectSampleModel,
    ReportImportPayloadModel,
    SampleImportPayloadModel,
    TBPExperimentModel,
    UpdateSampleModel,
    UpdateWellModel,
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


@pytest.mark.parametrize("geology_id", GEOLOGY_IDS)
def test_a_well_s_geology_id_reads_as_an_integer_the_wells_filter_and_update_take(
    transport, httpx_mock, geology_id
):
    well_json = {
        "id": 1,
        "samples": [],
        **{f"{name.removesuffix('_id')}_name": None for name in GEOLOGY_IDS},
        geology_id: 3.0,
    }
    httpx_mock.add_response(url=f"{BASE_URL}/wells/1", json=well_json)
    httpx_mock.add_response(
        url=f"{BASE_URL}/regions/1/wells?{geology_id}=3",
        json={"wells": [], "pagination": {"next_cursor": None, "prev_cursor": None}},
    )
    httpx_mock.add_response(method="PUT", url=f"{BASE_URL}/wells/1", json=well_json)
    wells = Wells(transport)

    well = wells.get(1)
    wells.list(
        1,
        formation_id=well.formation_id,
        formation_zone_id=well.formation_zone_id,
        field_id=well.field_id,
        field_segment_id=well.field_segment_id,
        basin_id=well.basin_id,
        sub_basin_id=well.sub_basin_id,
    )
    wells.update(1, UpdateWellModel.model_validate({geology_id: getattr(well, geology_id)}))

    read = getattr(well, geology_id)
    assert (type(read), read) == (int, 3)
    assert json.loads(httpx_mock.get_requests()[-1].content) == {geology_id: 3}
