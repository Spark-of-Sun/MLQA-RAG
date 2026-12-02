"""ASGI entry point for the answer-flow host (port 8008): `uvicorn gateway_inprocess.answers_asgi:app`."""

from gateway_inprocess.answers import create_app

app = create_app()
