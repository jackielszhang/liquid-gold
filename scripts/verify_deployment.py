"""Check that Pages serves the JSON produced by this run, rather than an old deployment."""

import json
import sys
import time
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.fetch_sources import fetch_bytes


def verify_deployment(base_url: str, public_dir: Path, attempts: int = 12) -> None:
    paths = ("v1/latest.json", "v1/index.json", "v1/months/current.json")
    expected = {path: json.loads((public_dir / path).read_text()) for path in paths}
    error = ""
    for attempt in range(attempts):
        try:
            for path in paths:
                body, _, _ = fetch_bytes(f"{base_url.rstrip('/')}/{path}?verify={time.time_ns()}")
                if json.loads(body) != expected[path]:
                    raise ValueError(f"{path} does not match this run")
            print("Verified live Pages latest, index and current month JSON")
            return
        except (OSError, ValueError) as exc:
            error = str(exc)
            if attempt < attempts - 1:
                time.sleep(10)
    raise RuntimeError(f"Pages verification failed: {error}")


if __name__ == "__main__":
    verify_deployment(sys.argv[1], Path(__file__).resolve().parents[1] / "public")
