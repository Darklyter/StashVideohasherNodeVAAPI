# Give settings missing from an older config.py their defaults before any helper reads them.
from helpers import config_defaults  # noqa: F401
