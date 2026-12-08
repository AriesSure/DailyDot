"""Explicit, opt-in infrastructure diagnostic; no report business tasks."""

import re

import sqlalchemy as sa
from flask import current_app

from app.extensions import db


def register_infrastructure_tasks(celery):
    """Register only on this application, without shared callbacks."""
    @celery.task(name='dailydot.infrastructure_probe', bind=True,
                 shared=False, lazy=False, ignore_result=True)
    def infrastructure_probe(self, correlation_id):
        if not current_app.config.get('CELERY_PROBE_ENABLED', False):
            raise ValueError('infrastructure_probe_disabled')
        if (not isinstance(correlation_id, str)
                or re.fullmatch(r'[0-9a-f]{32}', correlation_id) is None):
            raise ValueError('infrastructure_correlation_invalid')
        try:
            with db.engine.connect() as connection:
                if connection.execute(sa.text('SELECT 1')).scalar_one() != 1:
                    raise ValueError
        except Exception:
            current_app.logger.error('infrastructure_probe_failed')
            raise RuntimeError('infrastructure_probe_failed') from None
        task_id = self.request.id
        safe_id = (task_id if isinstance(task_id, str)
                   and re.fullmatch(r'[0-9a-f-]{1,36}', task_id) else 'direct')
        current_app.logger.info(
            'infrastructure_probe_success task_id=%s correlation_id=%s',
            safe_id, correlation_id,
        )

    @celery.task(name='dailydot.weekly_report', shared=False, lazy=False,
                 ignore_result=True)
    def weekly_report(task_id):
        from app.ai.service import execute_weekly_report_task
        execute_weekly_report_task(db.engine, task_id)
