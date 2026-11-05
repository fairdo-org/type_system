#!/usr/bin/env python3
"""Generate one Handle batch file per invocation from FDO JSON records.

Supported modes:

    core       Generate the core FDO type-system batch file.
    project    Generate a project/application type-definition batch file.
    instances  Generate a batch file containing application FDO instances.

Examples (configuration is read from .env by default):

    python create_handle_batch.py core type-system.batch CREATE
    python create_handle_batch.py project avefi_agent_types.batch CREATE
    python create_handle_batch.py instances avefi_instances.batch CREATE

Each mode processes exactly one input JSON file.  The project and instances
modes additionally load the core/application type definitions as PID
registries so references can be mapped to the appropriate Handle prefix.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional when env vars are exported directly
    def load_dotenv() -> bool:
        return False

load_dotenv()

PID_RE = re.compile(r"^0\.FDO/[A-Za-z0-9_-]+$")
PID_TOKEN_RE = re.compile(r"0\.FDO/[A-Za-z0-9_-]+")
ACTION_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
HS_ADMIN_INDEX = 100
MAX_HANDLE_INDEX = 65535
DEFAULT_TTL = 86400


class BatchGenerationError(Exception):
    """Raised when an input record cannot safely be encoded as a batch file."""


def require_setting(value: str | None, name: str) -> str:
    if value is None or not value.strip():
        raise BatchGenerationError(
            f"Missing configuration {name}. Set it in .env or pass the corresponding option."
        )
    return value.strip()


def normalize_prefix(value: str, name: str) -> str:
    prefix = value.strip().rstrip("/")
    if not prefix or any(ch.isspace() for ch in prefix):
        raise BatchGenerationError(f"{name} must be a non-empty Handle prefix without whitespace.")
    return prefix


def load_json_object(path: str, description: str) -> dict[str, Any]:
    file_path = Path(path)
    if not file_path.is_file():
        raise BatchGenerationError(f"{description} file not found: {file_path}")
    try:
        with file_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise BatchGenerationError(
            f"Invalid JSON in {description} file {file_path} at line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from exc
    except OSError as exc:
        raise BatchGenerationError(f"Cannot read {description} file {file_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchGenerationError(f"{description} JSON must have an object at the top level.")
    return data


def collect_pid_set(data: dict[str, Any], description: str) -> set[str]:
    pids = set(data.keys())
    invalid = sorted(pid for pid in pids if not isinstance(pid, str) or not PID_RE.fullmatch(pid))
    if invalid:
        raise BatchGenerationError(
            f"{description} contains top-level keys that are not placeholder PIDs: {invalid[:5]}"
        )
    return pids


def remap_pid(
    pid: str,
    core_pids: set[str],
    app_pids: set[str],
    core_prefix: str,
    app_prefix: str | None,
    *,
    unknown_namespace: str | None = None,
) -> str:
    """Map a placeholder PID according to its definition namespace."""
    if not PID_RE.fullmatch(pid):
        raise BatchGenerationError(f"Invalid placeholder PID: {pid!r}")

    local_part = pid.removeprefix("0.FDO/")
    if pid in core_pids:
        return f"{core_prefix}/{local_part}"
    if pid in app_pids:
        if app_prefix is None:
            raise BatchGenerationError(
                f"PID {pid!r} belongs to the application namespace, but APP_PREFIX is not configured."
            )
        return f"{app_prefix}/{local_part}"
    if unknown_namespace == "app":
        if app_prefix is None:
            raise BatchGenerationError("APP_PREFIX is required for application instance handles.")
        return f"{app_prefix}/{local_part}"
    if unknown_namespace == "core":
        return f"{core_prefix}/{local_part}"
    raise BatchGenerationError(
        f"Unknown PID reference {pid!r}. It is defined neither in the core type system "
        "nor in the application type definitions. Check spelling and type-definition files."
    )


def remap_text(
    value: str,
    core_pids: set[str],
    app_pids: set[str],
    core_prefix: str,
    app_prefix: str | None,
) -> str:
    """Remap known PID references embedded in prose, leaving ordinary text alone."""
    def replace(match: re.Match[str]) -> str:
        return remap_pid(match.group(0), core_pids, app_pids, core_prefix, app_prefix)

    return PID_TOKEN_RE.sub(replace, value)


def remap_value(
    value: Any,
    core_pids: set[str],
    app_pids: set[str],
    core_prefix: str,
    app_prefix: str | None,
    *,
    context: str,
) -> Any:
    """Recursively remap PIDs in scalar values and nested combination objects."""
    if isinstance(value, str):
        if PID_RE.fullmatch(value):
            return remap_pid(value, core_pids, app_pids, core_prefix, app_prefix)
        return remap_text(value, core_pids, app_pids, core_prefix, app_prefix)

    if isinstance(value, dict):
        remapped: dict[str, Any] = {}
        for key, nested_value in value.items():
            if not isinstance(key, str):
                raise BatchGenerationError(f"Non-string object key in {context}: {key!r}")
            new_key = (
                remap_pid(key, core_pids, app_pids, core_prefix, app_prefix)
                if PID_RE.fullmatch(key)
                else key
            )
            if new_key in remapped:
                raise BatchGenerationError(
                    f"PID remapping creates a duplicate nested key in {context}: {new_key}"
                )
            remapped[new_key] = remap_value(
                nested_value,
                core_pids,
                app_pids,
                core_prefix,
                app_prefix,
                context=f"{context}.{key}",
            )
        return remapped

    if isinstance(value, list):
        return [
            remap_value(
                item,
                core_pids,
                app_pids,
                core_prefix,
                app_prefix,
                context=f"{context}[{index}]",
            )
            for index, item in enumerate(value)
        ]

    if value is None or isinstance(value, (bool, int, float)):
        return value

    raise BatchGenerationError(f"Unsupported JSON value in {context}: {type(value).__name__}")


def encode_handle_value(value: Any, context: str) -> str:
    if isinstance(value, (dict, list)):
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif value is None:
        encoded = "null"
    elif isinstance(value, bool):
        encoded = "true" if value else "false"
    else:
        encoded = str(value)

    if "\n" in encoded or "\r" in encoded:
        raise BatchGenerationError(
            f"A line break in {context} cannot be represented safely in a Handle batch value."
        )
    return encoded


def validate_record_ids(
    records: dict[str, Any],
    mode: str,
    core_pids: set[str],
    app_pids: set[str],
) -> None:
    """Catch a wrong input file before writing handles into the wrong namespace."""
    for record_id in records:
        if not isinstance(record_id, str) or not PID_RE.fullmatch(record_id):
            raise BatchGenerationError(f"Invalid record PID: {record_id!r}")

        if mode == "core" and record_id not in core_pids:
            raise BatchGenerationError(
                f"Record {record_id!r} is not defined in the core type system. "
                "Check that the core mode received the core type-system JSON."
            )
        if mode == "project" and record_id not in app_pids:
            raise BatchGenerationError(
                f"Record {record_id!r} is not defined in the project type definitions. "
                "Check that the project mode received the application type-definition JSON."
            )
        if mode == "instances" and (record_id in core_pids or record_id in app_pids):
            raise BatchGenerationError(
                f"Record {record_id!r} is a type/profile definition, not an application instance. "
                "Check that the instances mode received the instance JSON."
            )


def build_batch(
    records: dict[str, Any],
    mode: str,
    action: str,
    core_pids: set[str],
    app_pids: set[str],
    core_prefix: str,
    app_prefix: str | None,
    admin_index: str,
    admin_handle: str,
    ttl: int,
) -> str:
    if not ACTION_RE.fullmatch(action):
        raise BatchGenerationError("Action must be one uppercase batch command, e.g. CREATE or MODIFY.")
    if not admin_index.isdigit() or not (1 <= int(admin_index) <= MAX_HANDLE_INDEX):
        raise BatchGenerationError("ADMIN_INDEX must be an integer between 1 and 65535.")
    if not admin_handle or any(ch.isspace() for ch in admin_handle):
        raise BatchGenerationError("ADMIN_HANDLE must be a non-empty Handle without whitespace.")
    if not (1 <= ttl <= 2**31 - 1):
        raise BatchGenerationError("TTL must be a positive integer.")

    validate_record_ids(records, mode, core_pids, app_pids)
    lines: list[str] = []

    for record_id, attributes in records.items():
        record_namespace = "core" if mode == "core" else "app"
        target_handle = remap_pid(
            record_id,
            core_pids,
            app_pids,
            core_prefix,
            app_prefix,
            unknown_namespace=record_namespace if mode != "instances" else "app",
        )
        if not isinstance(attributes, list):
            raise BatchGenerationError(f"Attributes for {record_id} must be a list.")

        lines.append(f"{action} {target_handle}")
        lines.append(
            f"{HS_ADMIN_INDEX} HS_ADMIN {ttl} 1110 ADMIN "
            f"{admin_index}:111111111111:{admin_handle}"
        )

        handle_index = 1
        for attribute_number, attribute in enumerate(attributes, start=1):
            if not isinstance(attribute, dict) or len(attribute) != 1:
                raise BatchGenerationError(
                    f"Attribute #{attribute_number} in {record_id} must be an object with exactly one key."
                )
            key, value = next(iter(attribute.items()))
            if not isinstance(key, str) or not PID_RE.fullmatch(key):
                raise BatchGenerationError(
                    f"Attribute key #{attribute_number} in {record_id} is not a placeholder PID: {key!r}"
                )

            mapped_key = remap_pid(key, core_pids, app_pids, core_prefix, app_prefix)
            mapped_value = remap_value(
                value,
                core_pids,
                app_pids,
                core_prefix,
                app_prefix,
                context=f"{record_id}[{key}]",
            )
            # Handle index 100 is reserved for HS_ADMIN.
            if handle_index == HS_ADMIN_INDEX:
                handle_index += 1
            if handle_index > MAX_HANDLE_INDEX:
                raise BatchGenerationError(f"Too many attributes in record {record_id}.")

            encoded_value = encode_handle_value(mapped_value, f"{record_id}[{key}]")
            lines.append(f"{handle_index} {mapped_key} {ttl} 1110 UTF8 {encoded_value}")
            handle_index += 1

        lines.append("")

    return "\n".join(lines) + "\n"


def add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--core-prefix", default=os.getenv("CORE_PREFIX"),
                        help="Handle prefix for core type-system PIDs (or CORE_PREFIX in .env)")
    parser.add_argument("--app-prefix", default=os.getenv("APP_PREFIX"),
                        help="Handle prefix for project-specific PIDs and instances (or APP_PREFIX in .env)")
    parser.add_argument("--privkey", default=os.getenv("NAME_OF_PRIVKEY"),
                        help="Path to the Handle administrator private key (or NAME_OF_PRIVKEY in .env)")
    parser.add_argument("--admin-index", default=os.getenv("ADMIN_INDEX"),
                        help="Administrator handle index (or ADMIN_INDEX in .env)")
    parser.add_argument("--admin-handle", default=os.getenv("ADMIN_HANDLE"),
                        help="Administrator Handle (or ADMIN_HANDLE in .env)")
    parser.add_argument("--ttl", type=int, default=int(os.getenv("TTL", str(DEFAULT_TTL))),
                        help=f"Value TTL in seconds (default: {DEFAULT_TTL})")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate one Handle batch file per call: core, project, or instances."
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    core_parser = subparsers.add_parser("core", help="Generate a batch for the core type system")
    core_parser.add_argument("output_batch", help="Path of the generated Handle batch file")
    core_parser.add_argument("action", nargs="?", default="CREATE", help="Handle action (default: CREATE)")
    core_parser.add_argument("--input-json", default=os.getenv("CORE_TYPE_SYSTEM_JSON"),
                              help="Core type-system JSON (default: CORE_TYPE_SYSTEM_JSON in .env)")
    add_common_options(core_parser)

    project_parser = subparsers.add_parser("project", help="Generate a batch for project-specific type definitions")
    project_parser.add_argument("output_batch", help="Path of the generated Handle batch file")
    project_parser.add_argument("action", nargs="?", default="CREATE", help="Handle action (default: CREATE)")
    project_parser.add_argument("--input-json", default=os.getenv("APP_TYPE_DEFINITIONS_JSON"),
                                help="Project type-definition JSON (default: APP_TYPE_DEFINITIONS_JSON in .env)")
    project_parser.add_argument("--core-types", default=os.getenv("CORE_TYPE_SYSTEM_JSON"),
                                help="Core type-system JSON used to classify references")
    add_common_options(project_parser)

    instances_parser = subparsers.add_parser("instances", help="Generate a batch for application instances")
    instances_parser.add_argument("output_batch", help="Path of the generated Handle batch file")
    instances_parser.add_argument("action", nargs="?", default="CREATE", help="Handle action (default: CREATE)")
    instances_parser.add_argument("--input-json", default=os.getenv("APP_INSTANCES_JSON"),
                                  help="Application instances JSON (default: APP_INSTANCES_JSON in .env)")
    instances_parser.add_argument("--core-types", default=os.getenv("CORE_TYPE_SYSTEM_JSON"),
                                  help="Core type-system JSON used to classify references")
    instances_parser.add_argument("--app-types", default=os.getenv("APP_TYPE_DEFINITIONS_JSON"),
                                  help="Project type-definition JSON used to classify references")
    add_common_options(instances_parser)

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        core_prefix = normalize_prefix(
            require_setting(args.core_prefix, "CORE_PREFIX / --core-prefix"), "CORE_PREFIX"
        )
        app_prefix: str | None = None
        if args.mode in {"project", "instances"}:
            app_prefix = normalize_prefix(
                require_setting(args.app_prefix, "APP_PREFIX / --app-prefix"), "APP_PREFIX"
            )

        private_key = require_setting(args.privkey, "NAME_OF_PRIVKEY / --privkey")
        admin_index = require_setting(args.admin_index, "ADMIN_INDEX / --admin-index")
        admin_handle = require_setting(args.admin_handle, "ADMIN_HANDLE / --admin-handle")
        if not Path(private_key).is_file():
            raise BatchGenerationError(f"Private-key file not found: {private_key}")

        input_path = require_setting(args.input_json, "--input-json / matching JSON path in .env")
        input_records = load_json_object(input_path, f"{args.mode} input")

        if args.mode == "core":
            core_data = input_records
            core_pids = collect_pid_set(core_data, "Core type system")
            app_pids: set[str] = set()
        else:
            core_types_path = require_setting(args.core_types, "CORE_TYPE_SYSTEM_JSON / --core-types")
            core_data = load_json_object(core_types_path, "core type system")
            core_pids = collect_pid_set(core_data, "Core type system")

            if args.mode == "project":
                app_data = input_records
            else:  # instances mode
                app_types_path = require_setting(args.app_types, "APP_TYPE_DEFINITIONS_JSON / --app-types")
                app_data = load_json_object(app_types_path, "application type definitions")
            app_pids = collect_pid_set(app_data, "Application type definitions")

            overlap = core_pids & app_pids
            if overlap:
                raise BatchGenerationError(
                    "PID placeholder(s) are defined in both the core and application type systems; "
                    f"their namespace would be ambiguous: {', '.join(sorted(overlap))}"
                )

        batch_text = build_batch(
            input_records,
            args.mode,
            args.action,
            core_pids,
            app_pids,
            core_prefix,
            app_prefix,
            admin_index,
            admin_handle,
            args.ttl,
        )

        output_path = Path(args.output_batch)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_text = (
            f"AUTHENTICATE PUBKEY:{admin_index}:{admin_handle}\n"
            f"{private_key}\n\n"
            f"{batch_text}"
        )
        output_path.write_text(output_text, encoding="utf-8", newline="\n")

        print(f"Generated {output_path} with {len(input_records)} record(s) in '{args.mode}' mode.")
        print(f"Core PID prefix: {core_prefix}")
        if app_prefix is not None:
            print(f"Application PID prefix: {app_prefix}")
        return 0

    except (BatchGenerationError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
