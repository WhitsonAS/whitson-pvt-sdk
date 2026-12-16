import json
from typing import get_args

import pytest
from pydantic import TypeAdapter

from whitson_pvt_sdk.v2.models import (
    CompositionImportPayloadModel,
    ExperimentImportPayloadModel,
    Experiments,
    FileImportPayloadModel,
    GasFvfUnit,
    MultiContactExperimentModel,
    ReportImportPayloadModel,
    SampleImportPayloadModel,
    TBPExperimentModel,
    UpdateSampleModel,
    WellImportPayloadModel,
)
from whitson_pvt_sdk.v2.resources import Samples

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
