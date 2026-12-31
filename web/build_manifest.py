"""Write a Chrome manifest for the packaging stage, leaving the sources intact."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys


def render(source, instant):
    data = json.loads(source.read_text(encoding="utf-8"))
    now = instant.astimezone(timezone.utc)
    # Chrome accepts up to four numeric components, each below 65536.
    data["version"] = f"{now.year}.{now.month * 100 + now.day}.{now.hour * 100 + now.minute}.{now.second}"
    return json.dumps(data, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    print(render(Path(sys.argv[1]), datetime.now(timezone.utc)))
