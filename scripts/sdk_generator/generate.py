import argparse
import difflib
import json
import re
import sys
import tempfile
from collections import defaultdict
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any
from uuid import uuid4

from datamodel_code_generator import GenerateConfig, InputFileType, PythonVersion, generate
from datamodel_code_generator.enums import DataModelType
from datamodel_code_generator.format import Formatter
from datamodel_code_generator.parser import LiteralType
from pydantic import BaseModel

from sdk_generator.config import GENERATED_DIR, HTTP_METHODS, LATEST_VERSION, SUPPORTED_VERSIONS
from sdk_generator.models import Endpoint
from sdk_generator.openapi import (
    SCHEMA_REF_PREFIX,
    load_openapi,
    parse_endpoints,
    undiscriminated_unions,
)
from sdk_generator.render import format_python, render_resources

LIST_TYPE_ALIAS_RE = re.compile(
    r'^([A-Za-z_]\w*) = TypeAliasType\("([A-Za-z_]\w*)", (list\[.+\])\)$',
    re.MULTILINE,
)
UNION_ALIAS_RE = re.compile(
    r'^(\w+) = TypeAliasType\(\s*"\1",\s*(\w+(?:\s*\|\s*\w+)+),?\s*\)$',
    re.MULTILINE,
)


def main() -> None:
    args = parse_args()
    spec = load_openapi(args.version, args.openapi, args.base_url)
    model_classes = (
        model_class_names(GENERATED_DIR / args.version / "models.py")
        if args.endpoints_only
        else generate_models(
            args.version,
            spec,
            check=args.check,
            reuse_model=args.reuse_model,
            collapse_reuse_models=args.collapse_reuse_models,
        )
    )
    if not args.models_only:
        generate_endpoints(args.version, spec, model_classes, check=args.check)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate whitson PVT SDK models and endpoint wrappers."
    )
    parser.add_argument(
        "version",
        nargs="?",
        choices=SUPPORTED_VERSIONS,
        default=LATEST_VERSION,
        help=f"API version; defaults to the latest, {LATEST_VERSION}.",
    )
    parser.add_argument("--base-url", default="http://localhost:4000/external")
    parser.add_argument("--openapi", type=Path, help="OpenAPI JSON file instead of a live API.")
    parser.add_argument("--models-only", action="store_true")
    parser.add_argument("--reuse-model", action="store_true")
    parser.add_argument("--collapse-reuse-models", action="store_true")
    parser.add_argument("--endpoints-only", action="store_true")
    parser.add_argument(
        "--check", action="store_true", help="Diff generated output without writing files."
    )
    args = parser.parse_args()
    if args.models_only and args.endpoints_only:
        parser.error("--models-only and --endpoints-only are mutually exclusive")
    return args


def generate_models(
    version: str,
    spec: dict[str, Any],
    *,
    check: bool,
    reuse_model: bool,
    collapse_reuse_models: bool,
) -> set[str]:
    output = GENERATED_DIR / version / "models.py"
    if check:
        with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
            target = Path(tmp) / "models.py"
            generate_model_file(
                version,
                spec,
                target,
                reuse_model=reuse_model,
                collapse_reuse_models=collapse_reuse_models,
            )
            assert_same(output, target.read_text())
            return model_class_names(target)
    generate_model_file(
        version,
        spec,
        output,
        reuse_model=reuse_model,
        collapse_reuse_models=collapse_reuse_models,
    )
    return model_class_names(output)


def model_class_names(models_file: Path) -> set[str]:
    module_name = f"generated_models_{uuid4().hex}"
    module_spec = spec_from_file_location(module_name, models_file)
    if module_spec is None or module_spec.loader is None:
        raise SystemExit(f"Cannot import generated models from {models_file}")
    module = module_from_spec(module_spec)
    sys.modules[module_name] = module
    try:
        module_spec.loader.exec_module(module)
    finally:
        del sys.modules[module_name]
    return {
        name
        for name, value in vars(module).items()
        if isinstance(value, type)
        and issubclass(value, BaseModel)
        and value.__module__ == module_name
    }


def generate_model_file(
    version: str,
    spec: dict[str, Any],
    target: Path,
    *,
    reuse_model: bool,
    collapse_reuse_models: bool,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    unions = undiscriminated_unions(spec)
    config = GenerateConfig(
        input_file_type=InputFileType.OpenAPI,
        input_filename=f"{version}/openapi.json",
        output=target,
        output_model_type=DataModelType.PydanticV2BaseModel,
        target_python_version=PythonVersion.PY_310,
        base_class="pydantic.BaseModel",
        keep_model_order=True,
        collapse_root_models=False,
        use_type_alias=True,
        reuse_model=reuse_model,
        collapse_reuse_models=collapse_reuse_models,
        snake_case_field=True,
        use_field_description=True,
        use_union_operator=True,
        use_standard_collections=True,
        use_standard_primitive_types=True,
        use_annotated=True,
        field_constraints=True,
        enum_field_as_literal=LiteralType.All,
        use_title_as_name=True,
        formatters=[Formatter.RUFF_CHECK, Formatter.RUFF_FORMAT],
        disable_timestamp=True,
        extra_template_data=response_extra_fields(spec, set().union(*unions.values())),
    )
    array_root_model_names = find_array_root_model_names(spec)
    generate(json.dumps(strip_schema_titles(spec)), config=config)
    restore_list_root_models(target, array_root_model_names)
    validate_unions_left_to_right(target, set(unions))


def validate_unions_left_to_right(target: Path, union_names: set[str]) -> None:
    if not union_names:
        return
    content = target.read_text()
    if missing := union_names - {name for name, _ in UNION_ALIAS_RE.findall(content)}:
        raise SystemExit(f"No generated union alias for {', '.join(sorted(missing))}")

    def left_to_right(match: re.Match[str]) -> str:
        name, union = match.groups()
        if name not in union_names:
            return match.group(0)
        return (
            f'{name} = TypeAliasType("{name}", '
            f'Annotated[{" ".join(union.split())}, Field(union_mode="left_to_right")])'
        )

    content = UNION_ALIAS_RE.sub(left_to_right, content).replace(
        "from __future__ import annotations\n",
        "from __future__ import annotations\n\nfrom typing import Annotated\n\n"
        "from pydantic import Field\n",
        1,
    )
    target.write_text(str(format_python(content)))


def response_extra_fields(
    spec: dict[str, Any], closed: set[str]
) -> defaultdict[str, dict[str, Any]]:
    schemas = spec.get("components", {}).get("schemas", {})
    reached: set[str] = set()
    pending: list[Any] = [
        operation.get("responses")
        for path_item in spec.get("paths", {}).values()
        for method, operation in path_item.items()
        if method in HTTP_METHODS
    ]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith(SCHEMA_REF_PREFIX) and ref not in reached:
                reached.add(ref)
                pending.append(schemas[ref.removeprefix(SCHEMA_REF_PREFIX)])
            pending.extend(value.values())
    return defaultdict(
        dict,
        {
            ref: {"extra_fields": "ignore"}
            for ref in reached
            if (name := ref.removeprefix(SCHEMA_REF_PREFIX)) not in closed
            and schemas[name].get("additionalProperties") is False
        },
    )


def find_array_root_model_names(spec: dict[str, Any]) -> set[str]:
    schemas = spec.get("components", {}).get("schemas", {})
    if not isinstance(schemas, dict):
        return set()
    return {
        name
        for name, schema in schemas.items()
        if isinstance(name, str) and isinstance(schema, dict) and schema.get("type") == "array"
    }


def restore_list_root_models(target: Path, model_names: set[str]) -> None:
    if not model_names:
        return
    content = target.read_text()
    restored = False

    def replace(match: re.Match[str]) -> str:
        nonlocal restored
        replacement = replace_list_type_alias(match, model_names)
        if replacement != match.group(0):
            restored = True
        return replacement

    content = LIST_TYPE_ALIAS_RE.sub(replace, content)
    if not restored:
        return
    target.write_text(ensure_pydantic_import(content, "RootModel"))


def replace_list_type_alias(match: re.Match[str], model_names: set[str]) -> str:
    name = match.group(1)
    alias_name = match.group(2)
    list_type = match.group(3)
    if name != alias_name or name not in model_names:
        return match.group(0)
    return f"class {name}(RootModel[{list_type}]):\n    root: {list_type}"


def ensure_pydantic_import(content: str, import_name: str) -> str:
    lines = content.splitlines()
    for index, line in enumerate(lines):
        prefix = "from pydantic import "
        if not line.startswith(prefix):
            continue
        imports = [name.strip() for name in line.removeprefix(prefix).split(",")]
        if import_name not in imports:
            imports.append(import_name)
            lines[index] = f"{prefix}{', '.join(sorted(imports))}"
        return "\n".join(lines) + "\n"

    insert_at = next(
        (
            index
            for index, line in enumerate(lines)
            if line.startswith("from typing_extensions import ")
        ),
        len(lines),
    )
    lines.insert(insert_at, f"from pydantic import {import_name}")
    return "\n".join(lines) + "\n"


def strip_schema_titles(value: object) -> object:
    if isinstance(value, dict):
        return {key: strip_schema_titles(child) for key, child in value.items() if key != "title"}
    if isinstance(value, list):
        return [strip_schema_titles(child) for child in value]
    return value


def generate_endpoints(
    version: str, spec: dict[str, Any], model_classes: set[str], *, check: bool
) -> None:
    endpoints = sorted(
        (
            endpoint.model_copy(update={"return_kind": "alias"})
            if endpoint.return_kind == "model" and endpoint.response_model not in model_classes
            else endpoint
            for endpoint in parse_endpoints(version, spec)
        ),
        key=lambda e: (e.resource, e.path, e.http_method),
    )
    detect_collisions(endpoints)

    by_resource: dict[str, list[Endpoint]] = defaultdict(list)
    for endpoint in endpoints:
        by_resource[endpoint.resource].append(endpoint)

    version_dir = GENERATED_DIR / version
    if not check:
        version_dir.mkdir(parents=True, exist_ok=True)
    generated: dict[Path, str] = {}
    generated[version_dir / "resources.py"] = render_resources(version, by_resource)

    # Format all files in one batch
    ordered = sorted(generated)
    contents = format_python([generated[p] for p in ordered])
    for path, content in zip(ordered, contents, strict=True):
        if check:
            assert_same(path, content)
        else:
            path.write_text(content)

    _print_summary(version, endpoints, by_resource, ordered)


def detect_collisions(endpoints: list[Endpoint]) -> None:
    by_func: dict[tuple[str, str], list[Endpoint]] = defaultdict(list)
    by_public: dict[tuple[str, str], list[Endpoint]] = defaultdict(list)
    for ep in endpoints:
        by_func[(ep.resource, ep.function_name)].append(ep)
        by_public[(ep.resource, ep.public_method_name)].append(ep)

    _raise_collisions(by_func, "function_name")
    _raise_collisions(by_public, "public method")


def _raise_collisions(grouped: dict[tuple[str, str], list[Endpoint]], field_name: str) -> None:
    for (resource, name), endpoints in grouped.items():
        if len(endpoints) <= 1:
            continue
        paths = ", ".join(f"{e.http_method.upper()} {e.path}" for e in endpoints)
        raise SystemExit(
            f"Collision: resource {resource!r} has duplicate {field_name} {name!r} "
            f"for endpoints: {paths}"
        )


def _print_summary(
    version: str,
    endpoints: list[Endpoint],
    by_resource: dict[str, list[Endpoint]],
    files: list[Path],
) -> None:
    n_overrides = sum(1 for ep in endpoints if ep.response_model is None or ep.body_kind != "none")
    print(f"  {version}: {len(by_resource)} resources, {len(endpoints)} endpoints", file=sys.stderr)
    if n_overrides:
        print(f"  {version}: {n_overrides} endpoints use overrides", file=sys.stderr)
    print(f"  generated: {', '.join(p.name for p in files)}", file=sys.stderr)


def assert_same(path: Path, generated: str) -> None:
    current = path.read_text() if path.exists() else ""
    if current == generated:
        return
    diff = "".join(
        difflib.unified_diff(
            current.splitlines(keepends=True),
            generated.splitlines(keepends=True),
            fromfile=str(path),
            tofile=f"{path} (generated)",
        )
    )
    sys.stderr.write(diff)
    raise SystemExit(1)
