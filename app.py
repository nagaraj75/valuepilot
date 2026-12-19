"""Vercel Python entrypoint: exposes the ValuePilot WSGI application."""

from valuepilot.web import app

__all__ = ["app"]
