"""Match the compact adversarial cases to actual pytest JUnit results."""

import json
import sys
from pathlib import Path
from xml.etree import ElementTree


def main(report: str):
    dataset = json.loads(Path(__file__).with_name("phase14_adversarial.json").read_text(encoding="utf-8"))
    tests = list(ElementTree.parse(report).iter("testcase"))
    missing = []
    for values in dataset["cases"]:
        case = dict(zip(dataset["columns"], values, strict=True))
        module, reference = case["test"].split(":", 1)
        if module == "browser":
            continue  # The disposable browser runner verifies this case.
        matches = [
            test for test in tests
            if module in test.attrib["classname"].split(".")
            and test.attrib["name"].split("[", 1)[0] == reference
        ]
        if any(test.find("error") is not None for test in matches):
            actual = "infrastructure or test setup error"
        elif any(test.find("failure") is not None for test in matches):
            actual = "failed assertion"
        elif not matches or any(test.find("skipped") is not None for test in matches):
            actual = "unverified"
        else:
            actual = case["expected"]
        if actual != case["expected"]:
            missing.append(case["case"])
        print(f'{case["case"]}: {actual} ({len(matches)} checks)')
    if missing:
        raise SystemExit(f"Unverified adversarial cases: {', '.join(missing)}")


if __name__ == "__main__":
    main(sys.argv[1])
