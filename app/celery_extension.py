"""Per-Flask-application Celery integration; initialization performs no I/O."""

from celery import Celery, Task


def init_celery(app):
    """Bind explicitly registered tasks to this app, never the default app."""
    if not app.config.get('CELERY_ENABLED'):
        raise ValueError('celery_disabled')
    if 'celery' in app.extensions:
        return app.extensions['celery']

    class FlaskTask(Task):
        abstract = True

        def __call__(self, *args, **kwargs):
            with app.app_context():
                return self.run(*args, **kwargs)

    celery = Celery(app.import_name, task_cls=FlaskTask, set_as_current=False)
    celery.conf.update(app.config['CELERY'])
    from app.tasks import register_infrastructure_tasks
    register_infrastructure_tasks(celery)
    app.extensions['celery'] = celery
    return celery
