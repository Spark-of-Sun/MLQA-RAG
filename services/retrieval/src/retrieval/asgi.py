"""ASGI entry point for the retrieval image: `uvicorn retrieval.asgi:app`."""

from retrieval.api import create_app

app = create_app()
