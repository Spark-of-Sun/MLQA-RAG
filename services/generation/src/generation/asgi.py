"""ASGI entry point for the generation image: `uvicorn generation.asgi:app`."""

from generation.api import create_app

app = create_app()
