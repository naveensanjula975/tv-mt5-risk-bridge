"""Entry point: python -m app"""

import sys

import uvicorn
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app


def main() -> int:
    try:
        settings = Settings()
    except ValidationError as exc:
        print(f"Configuration problem. Check your .env file.\n{exc}", file=sys.stderr)
        return 2
    # One process only: a second one would start a second trading worker.
    uvicorn.run(
        create_app(settings), host=settings.host, port=settings.port, workers=1, log_config=None
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
