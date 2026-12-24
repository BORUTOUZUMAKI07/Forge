"""Emit GitHub Actions ::error:: annotations for failed/errored JUnit XML pytest cases."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main(report_path: str = "pytest-report.xml") -> int:
    path = Path(report_path)
    if not path.is_file():
        print(f"::error title=pytest::No JUnit report produced at {report_path}")
        return 0
    root = ET.parse(path).getroot()  # nosec B314 - parses pytest output from same job
    for tc in root.iter("testcase"):
        cls = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        title = f"{cls}.{name}".strip(".")
        for el in (*tc.findall("failure"), *tc.findall("error")):
            msg = f"{el.attrib.get('message', '')} {(el.text or '')[:350]}"
            compact = " ".join(msg.replace("\r", " ").replace("\n", " ").split())[:450]
            print(f"::error title={title}::{compact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "pytest-report.xml"))
