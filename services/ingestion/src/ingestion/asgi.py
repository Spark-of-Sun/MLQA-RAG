"""ASGI entry point for the ingestion image: `uvicorn ingestion.asgi:app`."""

from ingestion.api import create_app

app = create_app()
