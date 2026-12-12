"""
Django Concurrent Test - Zero-config parallel testing with secure database templating.
"""

__version__ = "1.1.1"
__author__ = "Django Concurrent Test Team"
__email__ = "dev@example.com"

from .exceptions import (
    DatabaseTemplateException,
    SecurityException,
    UnsupportedDatabase,
    WorkerTimeout,
)
from .runner import ConcurrentTestRunner

__all__ = [
    "ConcurrentTestRunner",
    "DatabaseTemplateException",
    "WorkerTimeout",
    "SecurityException",
    "UnsupportedDatabase",
]
