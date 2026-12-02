"""ASGI entry point for the in-process gateway: `uvicorn gateway_inprocess.asgi:app`."""

from gateway_inprocess.app import create_app

app = create_app()
