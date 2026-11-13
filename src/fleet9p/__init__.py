"""Kubernetes-like replication and routing for 9P services."""

from .router import Backend, Router, RouterConfig

__all__ = ["Backend", "Router", "RouterConfig"]
