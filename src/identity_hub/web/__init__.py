"""Встраиваемое HTTP API Identity Hub."""

from identity_hub.web._app import create_identity_api
from identity_hub.web._auth import Principal

__all__ = ["Principal", "create_identity_api"]
