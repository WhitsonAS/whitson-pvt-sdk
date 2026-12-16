from pathlib import Path
from typing import get_args

from sdk_generator.models import EndpointOverride, SurfacePins, Version

ROOT = Path(__file__).resolve().parents[2]
SDK_DIR = ROOT / "whitson_pvt_sdk"
GENERATED_DIR = SDK_DIR / "_generated"

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
SUPPORTED_VERSIONS: tuple[Version, ...] = get_args(Version)
EXCLUDED_RESOURCES = {"authentication"}

OVERRIDES: dict[tuple[str, str, str], EndpointOverride] = {
    ("*", "get", "/reports/{report_id}/export"): EndpointOverride(
        resource="reports",
        function_name="export_report",
        public_method_name="export",
        response_model=None,
        return_kind="tuple_bytes_filename",
        filename_expr='f"report_{report_id}_export.zip"',
    ),
    ("*", "post", "/reports/import/preflight"): EndpointOverride(
        resource="reports",
        function_name="preflight_import",
        public_method_name="preflight_import",
        request_model="ImportArchiveOptions",
        body_kind="multipart",
    ),
    ("*", "post", "/reports/import"): EndpointOverride(
        resource="reports",
        function_name="import_report",
        public_method_name="import_archive",
        request_model="ImportArchiveOptions",
        body_kind="multipart",
    ),
    ("v2", "post", "/import-sessions"): EndpointOverride(
        request_model="ImportSessionCreateOptionsModel",
        body_kind="multipart",
    ),
    ("v2", "post", "/import-sessions/{import_session_id}/commit"): EndpointOverride(
        public_method_name="commit",
    ),
    ("v2", "delete", "/import-sessions/{import_session_id}"): EndpointOverride(
        public_method_name="delete",
    ),
    ("v2", "get", "/import-sessions/{import_session_id}/records"): EndpointOverride(
        public_method_name="list_records",
    ),
    (
        "v2",
        "patch",
        "/import-sessions/{import_session_id}/records/{import_record_id}/resolution",
    ): EndpointOverride(public_method_name="update_resolution"),
    ("*", "post", "/wells"): EndpointOverride(
        model_dump_expr='data.model_dump(exclude={"samples"}, exclude_unset=True)',
    ),
    # The API answers with only the id when the credential lacks the read scope; the
    # legacy client credentials 1.x sends have every scope, so it gets the full model.
    ("v2", "put", "/regions/{region_id}"): EndpointOverride(response_model="GetRegionModel"),
    ("v2", "put", "/wells/{well_id}"): EndpointOverride(response_model="GetWellModel"),
    ("v2", "put", "/wells/bulk"): EndpointOverride(response_model="WellsListModel"),
    ("v2", "put", "/samples/{sample_id}"): EndpointOverride(response_model="GetSampleModel"),
    ("v2", "put", "/samples/bulk"): EndpointOverride(response_model="GetSampleListModel"),
}

SURFACE_PINS = SurfacePins(
    kept_schemas={"GasFvfUnit": {"enum": ["m3/Sm3", "bbl/scf"], "type": "string"}},
    const_defaults=frozenset(
        (f"{kind}ImportPayloadModel", "entity_type")
        for kind in ("Composition", "Experiment", "File", "Report", "Sample", "Well")
    ),
    required=frozenset(
        {
            ("GetBlackOilTableModel", "feed_composition"),
            ("GetBlackOilTableModel", "injection_composition"),
            ("GetFluidModelModel", "adjusted_compositions"),
            ("GetProjectWithFluidModelsModel", "fluid_models"),
            ("GetProjectWithFluidModelsModel", "samples"),
            ("GetWellModel", "samples"),
        }
    ),
    substitutes={
        "GetCCEExperimentModel": "CCEExperimentModel",
        "GetCVDExperimentModel": "CVDExperimentModel",
        "GetDLEExperimentModel": "DLEExperimentModel",
        "GetMSSExperimentModel": "MSSExperimentModel",
        "GetTBPExperimentModel": "TBPExperimentModel",
        "GetVISCOExperimentModel": "VISCOExperimentModel",
        "GetSlimtubeExperimentModel": "SlimtubeExperimentModel",
        "GetSwellTestExperimentModel": "SwellTestExperimentModel",
        "GetMultiContactExperimentModel": "MultiContactExperimentModel",
    },
    widened={("MultiContactExperimentModel", "fvf_gas_unit"): ("FvfUnit", "GasFvfUnit")},
    integers=frozenset(
        (schema, f"{geology}_id")
        for schema in (
            "GetWellModel",
            "GetWellSimpleModel",
            "CreateWellModel",
            "UpdateWellModel",
            "UpdateWellItemModel",
        )
        for geology in (
            "formation",
            "formation_zone",
            "field",
            "field_segment",
            "basin",
            "sub_basin",
        )
    ),
)

RESOURCE_CLASS_NAMES = {
    "black_oil_tables": "BlackOilTables",
    "fluid_models": "FluidModels",
}

RESOURCE_ORDER = (
    "regions",
    "wells",
    "samples",
    "projects",
    "fluid_models",
    "black_oil_tables",
    "reports",
    "calculations",
)
