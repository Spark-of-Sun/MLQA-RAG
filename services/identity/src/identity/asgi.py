"""ASGI entry point for the identity image: `uvicorn identity.asgi:app`."""

from identity.api import create_app

app = create_app()
