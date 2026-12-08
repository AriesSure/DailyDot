"""Multi-environment configuration classes.

Usage:
    app.config.from_object(config_by_name['development'])
    app.config.from_object(config_by_name['testing'])
    app.config.from_object(config_by_name['production'])
"""

import os

# Root of the project (directory containing `app/`)
_basedir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_NON_PRODUCTION_SECRET_KEY = b'WR#&f&+%78er0we=%799eww+#7^90-;s'
_UNSAFE_PRODUCTION_SECRET_KEYS = {
    _NON_PRODUCTION_SECRET_KEY.decode('ascii'),
    'change-this-to-a-long-random-string',  # .env.example
}


class ProductionSecretKeyError(RuntimeError):
    """The production profile requires a deployer-provided signing key."""


def require_production_secret_key() -> str:
    key = os.environ.get('SECRET_KEY', '')
    candidate = key.strip()
    if len(candidate) < 32 or candidate in _UNSAFE_PRODUCTION_SECRET_KEYS:
        raise ProductionSecretKeyError('production_secret_key_required')
    return key


class Config:
    """Base configuration — shared by all environments."""
    SECRET_KEY = None
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ECHO = False

    UPLOAD_FOLDER = os.path.join(_basedir, 'app', 'data', 'uploads')
    MAX_CONTENT_LENGTH = 1 * 1024 * 1024  # 1 MB


class DevelopmentConfig(Config):
    SECRET_KEY = _NON_PRODUCTION_SECRET_KEY
    DEBUG = True
    SQLALCHEMY_ECHO = True
    SQLALCHEMY_DATABASE_URI = (
        os.environ.get('DATABASE_URL')
        or 'sqlite:///' + os.path.join(_basedir, 'app', 'data', 'data.sqlite')
    )


class TestingConfig(Config):
    SECRET_KEY = _NON_PRODUCTION_SECRET_KEY
    TESTING = True
    SQLALCHEMY_ECHO = False
    # Test-only overrides are read and validated by the application factory.
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'


class ProductionConfig(Config):
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        'DATABASE_URL',
        'mysql+pymysql://user:pass@localhost:3306/dailydot',
    )


config_by_name = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'production': ProductionConfig,
}


class CeleryConfigurationError(ValueError):
    """Fixed, credential-free asynchronous configuration error."""


def _celery_flag(name):
    value = os.environ.get(name, 'false').lower()
    if value not in {'true', 'false'}:
        raise CeleryConfigurationError('celery_flag_invalid')
    return value == 'true'


def celery_configuration(enable_celery=None):
    """Read per-factory configuration without contacting the broker."""
    import ipaddress
    import re
    import ssl
    from urllib.parse import urlsplit

    if enable_celery is not None and type(enable_celery) is not bool:
        raise CeleryConfigurationError('celery_flag_invalid')
    enabled = (_celery_flag('CELERY_ENABLED') if enable_celery is None
               else enable_celery)
    if not enabled:
        return {'CELERY_ENABLED': False}
    raw = os.environ.get('REDIS_URL', '')
    try:
        url = urlsplit(raw)
        host = url.hostname
        port = url.port
        if (not raw or any(c.isspace() or ord(c) < 32 for c in raw)
                or url.scheme not in {'redis', 'rediss'} or not host
                or url.query or url.fragment or '%' in host
                or (port is not None and not 1 <= port <= 65535)
                or not re.fullmatch(r'/[0-9]+|', url.path)):
            raise ValueError
        if url.netloc.endswith(':') or int(url.path[1:] or '0') > 15:
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pattern = r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?'
            if not re.fullmatch(pattern, host):
                raise ValueError
            if any(not label or len(label) > 63 or label.startswith('-')
                   or label.endswith('-') for label in host.split('.')):
                raise ValueError
    except (ValueError, UnicodeError):
        raise CeleryConfigurationError('celery_broker_invalid') from None
    settings = dict(
        broker_url=raw, task_serializer='json', accept_content=['json'],
        result_accept_content=['json'], result_backend=None,
        task_ignore_result=True, task_store_errors_even_if_ignored=False,
        timezone='Asia/Shanghai', enable_utc=True,
        broker_connection_retry_on_startup=True,
        broker_connection_max_retries=3, broker_connection_timeout=5,
    )
    if url.scheme == 'rediss':
        settings['broker_use_ssl'] = {'ssl_cert_reqs': ssl.CERT_REQUIRED}
    return {'CELERY_ENABLED': True, 'CELERY': settings,
            'CELERY_PROBE_ENABLED': _celery_flag('CELERY_PROBE_ENABLED')}
