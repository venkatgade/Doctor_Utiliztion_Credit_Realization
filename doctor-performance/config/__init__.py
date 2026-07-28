import pymysql

pymysql.install_as_MySQLdb()

try:
    from .celery import app as celery_app
except ModuleNotFoundError as exc:
    # Allow Django management commands to run in environments that do not
    # install the async worker stack. Celery remains required for workers.
    if exc.name != "celery":
        raise
    celery_app = None

__all__ = ("celery_app",)
