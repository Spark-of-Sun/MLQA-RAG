"""ASGI entry point for the audit image: `uvicorn audit.asgi:app`."""

from audit.api import create_app

app = create_app()
