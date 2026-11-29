"""Write the API contract to openapi.json at the repository root.

    python -m app.export_openapi           # regenerate after changing a route or schema
    python -m app.export_openapi --check   # exit 1 if openapi.json is out of date

horizon-web generates its typed client from this file on main (``npm run api:sync``).
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

OPENAPI_FILE = Path(__file__).resolve().parent.parent / "openapi.json"


def build_schema() -> dict[str, Any]:
    # The app refuses to start without a secret; the contract does not depend on its value.
    os.environ.setdefault("JWT_SECRET", "openapi-export-only-" + "x" * 32)
    from app.main import create_app

    return create_app().openapi()


def render() -> str:
    return json.dumps(build_schema(), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    content = render()
    if "--check" in argv:
        if not OPENAPI_FILE.exists() or OPENAPI_FILE.read_text(encoding="utf-8") != content:
            print("openapi.json is out of date: run python -m app.export_openapi", file=sys.stderr)
            return 1
        return 0
    OPENAPI_FILE.write_text(content, encoding="utf-8")
    print(f"wrote {OPENAPI_FILE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
