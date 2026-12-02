"""ASGI entry point for the citation_validator image: `uvicorn citation_validator.asgi:app`."""

from citation_validator.api import create_app

app = create_app()
