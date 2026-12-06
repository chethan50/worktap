"""WSGI entry point for production servers.

Linux / Docker:  gunicorn --workers 3 --bind 0.0.0.0:8000 wsgi:app
Windows:         python serve.py   (Waitress)

Run `flask --app app db upgrade` before starting a new version.
"""

from app import app  # noqa: F401
