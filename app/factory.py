"""Application factory — create_app() replaces the old module-level singleton."""

import os

from flask import Flask
from jinja2 import StrictUndefined

from app.config import config_by_name, require_production_secret_key
from app.extensions import db, init_extensions
import sqlalchemy as sa


def create_app(config_name: str | None = None, *, enable_celery=None) -> Flask:
    """Create and configure the Flask application.

    Parameters
    ----------
    config_name : str, optional
        One of 'development', 'testing', 'production'.
        Falls back to the ``FLASK_ENV`` env-var, then 'development'.

    Returns
    -------
    Flask
        Fully initialised application instance.
    """
    if config_name is None:
        config_name = os.environ.get('FLASK_ENV', 'development')

    config = config_by_name[config_name]
    if config_name == 'production':
        secret_key = require_production_secret_key()
    else:
        secret_key = os.environ.get('SECRET_KEY') or config.SECRET_KEY

    app = Flask(__name__)
    app.jinja_env.undefined = StrictUndefined
    app.config.from_object(config)
    app.config['SECRET_KEY'] = secret_key
    from app.config import celery_configuration
    app.config.update(celery_configuration(enable_celery))

    if app.testing:
        from app.testing_database import configure_testing_database
        configure_testing_database(app.config)

    # ── Extensions ──────────────────────────────────────────────
    init_extensions(app)
    if app.config['CELERY_ENABLED']:
        from app.celery_extension import init_celery
        init_celery(app)

    # ── Logging ─────────────────────────────────────────────────
    from app.logging_config import setup_logging
    setup_logging(app)

    # ── Blueprints ──────────────────────────────────────────────
    _register_blueprints(app)

    # ── Error handlers ──────────────────────────────────────────
    from app.error_handlers import register_error_handlers
    register_error_handlers(app)

    # ── Dev safety: auto-create missing tables on SQLite ────────
    _ensure_dev_tables(app)

    # ── Shell context ───────────────────────────────────────────
    import sqlalchemy.orm as so
    from app.extensions import db as _db

    @app.shell_context_processor
    def make_shell_context():
        return dict(db=_db, sa=sa, so=so)

    return app


# ── Helper ──────────────────────────────────────────────────────


def _register_blueprints(app: Flask) -> None:
    """Register all blueprint modules."""
    from app.blueprints.auth.routes import auth_bp
    from app.blueprints.main.routes import main_bp
    from app.blueprints.habits.routes import habits_bp
    from app.blueprints.todos.routes import todos_bp
    from app.blueprints.cards.routes import cards_bp
    from app.blueprints.stats.routes import stats_bp
    from app.blueprints.ai.routes import ai_bp
    from app.blueprints.agent.routes import agent_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(habits_bp)
    app.register_blueprint(todos_bp)
    app.register_blueprint(cards_bp)
    app.register_blueprint(stats_bp)
    app.register_blueprint(ai_bp)
    app.register_blueprint(agent_bp)


def _ensure_dev_tables(app: Flask) -> None:
    """Auto-create missing tables on SQLite (dev convenience).

    Avoids ``cards``-table-not-found errors when Alembic migrations
    haven't been run yet.  Harmless to call repeatedly.
    """
    if app.testing:
        return

    try:
        with app.app_context():
            backend = db.engine.url.get_backend_name()
            if backend != 'sqlite':
                return
            inspector = sa.inspect(db.engine)
            tables = set(inspector.get_table_names())
            if 'cards' not in tables:
                db.create_all()
    except Exception as exc:
        try:
            app.logger.warning("_ensure_dev_tables failed: %s", exc)
        except Exception:
            pass
