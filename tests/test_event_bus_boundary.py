"""Only the messaging and event-bus modules touch the raw NATS client."""

import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "src" / "ai_cli"
RAW_CLIENT_USE = re.compile(r"NATSClient\(|\.nc\.|\.js\.")


def test_given_the_package_source_when_scanned_then_only_the_messaging_and_bus_modules_touch_the_raw_client():
    offenders = sorted(
        f"{path.relative_to(SOURCE)}:{number}"
        for path in SOURCE.rglob("*.py")
        if path.name not in {"messaging.py", "event_bus.py"}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if RAW_CLIENT_USE.search(line)
    )

    assert offenders == []
