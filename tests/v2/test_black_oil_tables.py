import pytest

from whitson_pvt_sdk.v2.models import GetBlackOilTableModel, PaginatedBlackOilTablesModel
from whitson_pvt_sdk.v2.resources import BlackOilTables

BASE_URL = "https://dev.pvt.whitson.com/external/v2"


def composition_json(composition_id):
    return {
        "id": composition_id,
        "sample_id": 456,
        "components": [
            {
                "id": 1,
                "molar_composition_id": composition_id,
                "component_name": "C1",
                "molar_amount": 1.0,
            }
        ],
    }


@pytest.mark.parametrize("pressure_unit", ["Paa", "Pag"])
def test_get_black_oil_table_reads_pascal_pressure_units(transport, httpx_mock, pressure_unit):
    httpx_mock.add_response(
        url=f"{BASE_URL}/black-oil-tables/9",
        json={
            "id": 9,
            "feed_composition": composition_json(1),
            "injection_composition": None,
            "pressure_unit": pressure_unit,
            "reservoir_pressure_unit": pressure_unit,
            "reservoir_temperature_unit": "C",
            "gas_expansion_factor_unit": "Sm3/m3",
            "gas_formation_volume_factor_unit": "bbl/STB",
            "oil_formation_volume_factor_unit": "bbl/STB",
            "gas_viscosity_unit": "cP",
            "oil_viscosity_unit": "cP",
            "solution_cgr_unit": "Sm3/1e6-Sm3",
            "solution_gor_unit": "Sm3/Sm3",
            "rows": [],
            "surface_process": {
                "id": 3,
                "pressure_unit": pressure_unit,
                "temperature_unit": "C",
                "stages": [
                    {
                        "stage_index": 0,
                        "surface_process_id": 3,
                        "pressure": 1.0,
                        "temperature": 15.0,
                    }
                ],
            },
        },
    )

    table = BlackOilTables(transport).get(9)

    assert isinstance(table, GetBlackOilTableModel)
    assert [
        table.pressure_unit,
        table.reservoir_pressure_unit,
        table.surface_process.pressure_unit,
    ] == [pressure_unit] * 3
    assert table.feed_composition.id == 1
    assert table.injection_composition is None


@pytest.mark.parametrize("pressure_unit", ["Paa", "Pag"])
def test_list_black_oil_tables_reads_pascal_pressure_units(transport, httpx_mock, pressure_unit):
    httpx_mock.add_response(
        url=f"{BASE_URL}/fluid-models/3/black-oil-tables",
        json={
            "black_oil_tables": [
                {
                    "id": 9,
                    "reservoir_pressure_unit": pressure_unit,
                    "reservoir_temperature_unit": "C",
                }
            ],
            "pagination": {"next_cursor": None, "prev_cursor": None},
        },
    )

    page = BlackOilTables(transport).list(fluid_model_id=3)

    assert isinstance(page, PaginatedBlackOilTablesModel)
    assert [table.reservoir_pressure_unit for table in page.black_oil_tables] == [pressure_unit]
