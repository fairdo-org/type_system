#!/usr/bin/env python3
"""
Convert a FDO type-system JSON file into FDO XML.

Usage:
    python json_to_fdo_xml.py type-system.json
    python json_to_fdo_xml.py type-system.json -o type-system.xml
    python json_to_fdo_xml.py type-system.json -o type-system.xml --schema fdo.xsd

The JSON root is expected to be an object:
    {
        "record PID": [
            {"attribute PID": "simple value"},
            {"attribute PID": {"field name": "field value"}}
        ]
    }

Simple values are written as fdo:Value.
Object values are written as fdo:Object containing fdo:Field elements.
"""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NAMESPACE = "https://www.fairdo.org/xml/1.0"
XSI_NAMESPACE = "http://www.w3.org/2001/XMLSchema-instance"

ET.register_namespace("fdo", NAMESPACE)
ET.register_namespace("xsi", XSI_NAMESPACE)


def tag(local_name):
    return f"{{{NAMESPACE}}}{local_name}"


def value_as_text(value, context):
    """Convert JSON scalar values to XML text without losing boolean spelling."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    raise TypeError(
        f"{context}: expected a string, number or boolean; "
        f"got {type(value).__name__}"
    )


def convert(data):
    if not isinstance(data, dict):
        raise TypeError("The JSON root must be an object mapping record PIDs to attribute lists.")

    root = ET.Element(tag("TypeSystem"))
    root.set(
        f"{{{XSI_NAMESPACE}}}schemaLocation",
        f"{NAMESPACE} fdo.xsd",
    )

    # JSON object order is retained, so records follow their source order.
    for record_pid, attributes in data.items():
        if not isinstance(attributes, list):
            raise TypeError(
                f"Record {record_pid!r}: expected a list of attribute objects."
            )

        record = ET.SubElement(root, tag("FDORecord"))

        for index, item in enumerate(attributes, start=1):
            if not isinstance(item, dict) or len(item) != 1:
                raise TypeError(
                    f"Record {record_pid!r}, attribute #{index}: "
                    "expected an object with exactly one key."
                )

            pid, value = next(iter(item.items()))
            attribute = ET.SubElement(record, tag("Attribute"), {"pid": str(pid)})

            if isinstance(value, dict):
                obj = ET.SubElement(attribute, tag("Object"))
                for field_name, field_value in value.items():
                    field = ET.SubElement(
                        obj, tag("Field"), {"name": str(field_name)}
                    )
                    field.text = value_as_text(
                        field_value,
                        f"Record {record_pid!r}, attribute {pid!r}, "
                        f"field {field_name!r}",
                    )
            else:
                val = ET.SubElement(attribute, tag("Value"))
                val.text = value_as_text(
                    value, f"Record {record_pid!r}, attribute {pid!r}"
                )

    ET.indent(root, space="    ")
    return ET.ElementTree(root)


def main():
    parser = argparse.ArgumentParser(
        description="Convert a FDO type-system JSON file to FDO XML."
    )
    parser.add_argument("input", type=Path, help="Input JSON file")
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("type-system.xml"),
        help="Output XML file (default: type-system.xml)"
    )
    parser.add_argument(
        "--schema", type=Path,
        help="Optional XSD file; if supplied, validate the generated XML with lxml"
    )
    args = parser.parse_args()

    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        xml_tree = convert(data)
        xml_tree.write(
            args.output,
            encoding="UTF-8",
            xml_declaration=True,
        )

        if args.schema:
            try:
                from lxml import etree
            except ImportError:
                raise RuntimeError(
                    "XSD validation requires lxml. Install it with: "
                    "python -m pip install lxml"
                )
            schema_doc = etree.parse(str(args.schema))
            schema = etree.XMLSchema(schema_doc)
            xml_doc = etree.parse(str(args.output))
            schema.assertValid(xml_doc)

        print(f"Created: {args.output}")
        if args.schema:
            print("XSD validation: OK")
    except (OSError, json.JSONDecodeError, TypeError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
