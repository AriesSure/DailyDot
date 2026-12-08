"""Explicit asynchronous Worker entry: celery -A celery_app:celery worker."""

from app import create_app

# The explicit override cannot be disabled by CELERY_ENABLED=false.
flask_app = create_app(enable_celery=True)
celery = flask_app.extensions['celery']
