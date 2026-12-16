from typing import get_args

import pytest
from pydantic import TypeAdapter

from whitson_pvt_sdk.v2.models import (
    CompositionImportPayloadModel,
    ExperimentImportPayloadModel,
    Experiments,
    FileImportPayloadModel,
    GasFvfUnit,
    ReportImportPayloadModel,
    SampleImportPayloadModel,
    TBPExperimentModel,
    UpdateSampleModel,
    WellImportPayloadModel,
)


def test_experiments_still_names_the_experiments_a_sample_is_written_with():
    experiment = TypeAdapter(Experiments).validate_python(
        {"type": "TBP", "name": "TBP", "cuts": []}
    )

    assert type(experiment) is TBPExperimentModel
    assert UpdateSampleModel(experiments=[experiment]).experiments == [experiment]


def test_gas_fvf_unit_keeps_its_units():
    assert get_args(GasFvfUnit.__value__) == ("m3/Sm3", "bbl/scf")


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
