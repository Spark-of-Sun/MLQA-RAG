"""ASGI entry point for the gateway edge image (`SERVICE_TRANSPORT=http`): `uvicorn gateway.asgi:app`."""

from gateway.app import create_app

app = create_app()
