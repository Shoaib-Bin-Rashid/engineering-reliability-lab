"""ASGI entrypoint for uvicorn/gunicorn deployments."""

from rellab.app import create_app

app = create_app()
