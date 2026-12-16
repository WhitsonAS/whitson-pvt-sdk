import json

import pytest

from whitson_pvt_sdk.v2.models import (
    CCEExperimentModel,
    CreateSampleModel,
    CVDExperimentModel,
    DLEExperimentModel,
    GetSampleListModel,
    GetSampleModel,
    GetWellModel,
    MSSExperimentModel,
    MultiContactExperimentModel,
    SlimtubeExperimentModel,
    SwellTestExperimentModel,
    UpdateSampleItemModel,
    UpdateSampleListModel,
    UpdateSampleModel,
    UpdateWellItemModel,
    UpdateWellModel,
    UpdateWellsListModel,
    VISCOExperimentModel,
    WellsListModel,
)
from whitson_pvt_sdk.v2.resources import Samples, Wells

BASE_URL = "https://dev.pvt.whitson.com/external/v2"
UNASSIGNED_GEOLOGY = dict.fromkeys(
    (
        "basin_name",
        "sub_basin_name",
        "field_name",
        "field_segment_name",
        "formation_name",
        "formation_zone_name",
    ),
    None,
)
SAMPLE_PRESSURE_UNIT_FIELDS = (
    "drawdown_pressure_unit",
    "pressure_at_lab_unit",
    "pressure_when_sampled_unit",
    "reservoir_pressure_unit",
    "sep_pressure_unit",
    "transfer_pressure_unit",
)


def make_sample_json(**kwargs):
    return {"id": kwargs.pop("id", 1), "name": kwargs.pop("name", "Sample"), **kwargs}


def test_list_samples_returns_sample_list_model(transport, httpx_mock):
    httpx_mock.add_response(
        url="https://dev.pvt.whitson.com/external/v2/wells/1",
        json={"samples": [make_sample_json(name="S1"), make_sample_json(id=2, name="S2")]},
    )

    result = Samples(transport).list(1)

    assert isinstance(result, GetSampleListModel)
    assert len(result.samples) == 2


@pytest.mark.parametrize("method", ["create", "update"])
def test_new_sample_fields_and_experiment_types_round_trip(transport, httpx_mock, method):
    payload = {
        "name": "SSF sample",
        "well_id": 1,
        "type": "SEP",
        "fluid_type": "Oil",
        "primary_recombination_type": "ssf",
        "ssf_recombined_fluid_gor": 50.0,
        "ssf_recombined_fluid_gor_unit": "Sm3/m3",
        "ssf_flashed_oil_density": 0.8,
        "ssf_flashed_oil_density_unit": "g/cm3",
        "ssf_flashed_gas_specific_gravity": 0.7,
        "experiments": [
            {
                "type": "MultiContact",
                "name": "Contact",
                "direction": "Forward Contact",
                "temperature": 80.0,
                "temperature_unit": "C",
                "pressure": 100.0,
                "pressure_unit": "bara",
                "stages": [{"viscosity_oil": 1.2}],
            },
            {
                "type": "VISCO",
                "name": "Viscosity",
                "temperature": 80.0,
                "temperature_unit": "C",
                "saturation_pressure_type": "Bubblepoint",
                "stages": [
                    {
                        "pressure": 100.0,
                        "oil_density": 0.8,
                        "gas_density": 0.1,
                        "is_saturation_pressure": True,
                    }
                ],
            },
            {
                "type": "SwellTest",
                "name": "Swell",
                "temperature": 80.0,
                "temperature_unit": "C",
                "stage_data": [
                    {
                        "moles_injected": 10.0,
                        "saturation_pressure": 100.0,
                        "single_phase_viscosity_unit": "cP",
                        "cce_data": [{"pressure": 150.0, "single_phase_viscosity": 0.5}],
                    }
                ],
            },
        ],
    }
    httpx_mock.add_response(
        method="POST" if method == "create" else "PUT",
        url="https://dev.pvt.whitson.com/external/v2/samples"
        + ("" if method == "create" else "/1"),
        json={"id": 1, **payload},
    )
    samples = Samples(transport)
    if method == "create":
        result = samples.create(CreateSampleModel.model_validate(payload))
    else:
        result = samples.update(1, UpdateSampleModel.model_validate(payload))
    assert json.loads(httpx_mock.get_requests()[-1].content) == payload
    dumped = result.model_dump(exclude_unset=True)
    for name, value in payload.items():
        assert dumped[name] == value


def experiments_json(pressure_unit):
    measured_at = {"temperature": 80.0, "temperature_unit": "C", "is_primary": True}
    return [
        {"type": "CCE", "name": "CCE", **measured_at, "pressure_unit": pressure_unit, "stages": []},
        {
            "type": "CVD",
            "name": "CVD",
            **measured_at,
            "saturation_pressure_type": "Dewpoint",
            "pressure_unit": pressure_unit,
            "stages": [],
        },
        {
            "type": "DLE",
            "name": "DLE",
            **measured_at,
            "saturation_pressure_type": "Bubblepoint",
            "dle_experiment_type": "Standard DLE Experiment",
            "pressure_unit": pressure_unit,
            "stages": [],
        },
        {
            "type": "MSS",
            "name": "MSS",
            "is_primary": False,
            "pressure_unit": pressure_unit,
            "stages": [],
        },
        {
            "type": "VISCO",
            "name": "VISCO",
            **measured_at,
            "pressure_unit": pressure_unit,
            "stages": [],
        },
        {
            "type": "Slimtube",
            "name": "Slimtube",
            "is_primary": False,
            "average_pressure_unit": pressure_unit,
            "reported_minimum_miscibility_pressure_unit": pressure_unit,
            "target_injection_pressure_unit": pressure_unit,
            "stages": [
                {
                    "target_injection_pressure": 300.0,
                    "recovery_at_1_2_pore_volumes_injected": 0.9,
                    "recovery_stage_data": [],
                    "injection_pressure_unit": pressure_unit,
                    "pressure_difference_unit": pressure_unit,
                }
            ],
        },
        {
            "type": "SwellTest",
            "name": "Swell",
            **measured_at,
            "saturation_pressure_unit": pressure_unit,
            "stage_data": [
                {
                    "moles_injected": 10.0,
                    "saturation_pressure": 200.0,
                    "cce_data": [],
                    "pressure_unit": pressure_unit,
                }
            ],
        },
        {
            "type": "MultiContact",
            "name": "Contact",
            "direction": "Forward Contact",
            **measured_at,
            "pressure": 200.0,
            "pressure_unit": pressure_unit,
            "fvf_gas_unit": "bbl/STB",
            "stages": [{"pressure_unit": pressure_unit}],
        },
    ]


def sample_json(pressure_unit):
    return {
        "id": 1,
        "name": "Sample",
        **dict.fromkeys(SAMPLE_PRESSURE_UNIT_FIELDS, pressure_unit),
        "experiments": experiments_json(pressure_unit),
    }


def assert_sample_reads_released_units(sample, pressure_unit):
    assert {name: getattr(sample, name) for name in SAMPLE_PRESSURE_UNIT_FIELDS} == dict.fromkeys(
        SAMPLE_PRESSURE_UNIT_FIELDS, pressure_unit
    )
    cce, cvd, dle, mss, visco, slimtube, swell, contact = sample.experiments
    assert isinstance(cce, CCEExperimentModel)
    assert isinstance(cvd, CVDExperimentModel)
    assert isinstance(dle, DLEExperimentModel)
    assert isinstance(mss, MSSExperimentModel)
    assert isinstance(visco, VISCOExperimentModel)
    assert isinstance(slimtube, SlimtubeExperimentModel)
    assert isinstance(swell, SwellTestExperimentModel)
    assert isinstance(contact, MultiContactExperimentModel)
    assert [
        cce.pressure_unit,
        cvd.pressure_unit,
        dle.pressure_unit,
        mss.pressure_unit,
        visco.pressure_unit,
        slimtube.average_pressure_unit,
        slimtube.reported_minimum_miscibility_pressure_unit,
        slimtube.target_injection_pressure_unit,
        slimtube.stages[0].injection_pressure_unit,
        slimtube.stages[0].pressure_difference_unit,
        swell.saturation_pressure_unit,
        swell.stage_data[0].pressure_unit,
        contact.pressure_unit,
        contact.stages[0].pressure_unit,
    ] == [pressure_unit] * 14
    assert contact.fvf_gas_unit == "bbl/STB"


@pytest.mark.parametrize("pressure_unit", ["Paa", "Pag"])
def test_get_sample_reads_pascal_pressure_units_and_barrels_per_stock_tank_barrel(
    transport, httpx_mock, pressure_unit
):
    httpx_mock.add_response(url=f"{BASE_URL}/samples/1", json=sample_json(pressure_unit))

    sample = Samples(transport).get(1)

    assert isinstance(sample, GetSampleModel)
    assert_sample_reads_released_units(sample, pressure_unit)


@pytest.mark.parametrize("pressure_unit", ["Paa", "Pag"])
def test_get_well_reads_pascal_pressure_units_of_its_samples(transport, httpx_mock, pressure_unit):
    httpx_mock.add_response(
        url=f"{BASE_URL}/wells/1",
        json={
            "id": 1,
            "name": "Well",
            **UNASSIGNED_GEOLOGY,
            "samples": [sample_json(pressure_unit)],
        },
    )

    well = Wells(transport).get(1)

    assert isinstance(well, GetWellModel)
    assert_sample_reads_released_units(well.samples[0], pressure_unit)


def test_read_experiments_can_be_sent_back_in_an_update(transport, httpx_mock):
    httpx_mock.add_response(url=f"{BASE_URL}/samples/1", json=sample_json("bara"))
    httpx_mock.add_response(method="PUT", url=f"{BASE_URL}/samples/1", json=sample_json("bara"))
    samples = Samples(transport)

    experiments = samples.get(1).experiments
    samples.update(1, UpdateSampleModel(experiments=experiments))

    sent = json.loads(httpx_mock.get_requests()[-1].content)["experiments"]
    assert [experiment["type"] for experiment in sent] == [
        "CCE",
        "CVD",
        "DLE",
        "MSS",
        "VISCO",
        "Slimtube",
        "SwellTest",
        "MultiContact",
    ]
    assert all("is_primary" not in experiment for experiment in sent)


@pytest.mark.parametrize(
    "call,url,body,model",
    [
        (
            lambda transport: Samples(transport).update(1, UpdateSampleModel(name="Sample")),
            "/samples/1",
            {"id": 1, "name": "Sample", "reservoir_pressure_unit": "Paa"},
            GetSampleModel,
        ),
        (
            lambda transport: Samples(transport).update_bulk(
                UpdateSampleListModel([UpdateSampleItemModel(id=1, name="Sample")])
            ),
            "/samples/bulk",
            {"samples": [{"id": 1, "name": "Sample", "reservoir_pressure_unit": "Paa"}]},
            GetSampleListModel,
        ),
        (
            lambda transport: Wells(transport).update(1, UpdateWellModel(name="Well")),
            "/wells/1",
            {
                "id": 1,
                "name": "Well",
                **UNASSIGNED_GEOLOGY,
                "samples": [],
            },
            GetWellModel,
        ),
        (
            lambda transport: Wells(transport).update_bulk(
                UpdateWellsListModel([UpdateWellItemModel(id=1, name="Well")])
            ),
            "/wells/bulk",
            {
                "wells": [
                    {
                        "id": 1,
                        "name": "Well",
                        **UNASSIGNED_GEOLOGY,
                    }
                ]
            },
            WellsListModel,
        ),
    ],
    ids=["samples.update", "samples.update_bulk", "wells.update", "wells.update_bulk"],
)
def test_updates_return_the_full_model_the_legacy_credential_receives(
    transport, httpx_mock, call, url, body, model
):
    httpx_mock.add_response(method="PUT", url=f"{BASE_URL}{url}", json=body)

    result = call(transport)

    assert type(result) is model
    assert result.model_dump(exclude_unset=True) == body


def test_well_reads_ignore_fields_the_server_added_at_every_level(transport, httpx_mock):
    experiment = {
        **experiments_json("bara")[0],
        "added_experiment_field": {"nested": [1, 2]},
        "stages": [{"pressure": 200.0, "is_saturation_pressure": True, "added_stage_field": 1}],
    }
    httpx_mock.add_response(
        url=f"{BASE_URL}/wells/1",
        json={
            "id": 1,
            "name": "Well",
            **UNASSIGNED_GEOLOGY,
            "samples": [{"id": 7, "name": "S", "experiments": [experiment], "added": "x"}],
            "added_well_field": True,
        },
    )

    well = Wells(transport).get(1)

    [sample] = well.samples
    assert sample.experiments is not None
    [cce] = sample.experiments
    assert isinstance(cce, CCEExperimentModel)
    assert cce.stages[0].pressure == 200.0
    assert [well.model_extra, sample.model_extra, cce.model_extra, cce.stages[0].model_extra] == [
        None,
        None,
        None,
        None,
    ]
