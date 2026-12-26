"""The FastAPI backend and dashboard (SPEC 4.3 ``app``; P5-02, P5-03). ``create_app`` builds it; ``serve`` runs it.

Read-only views of the book, the radar, certifications, risk status and the journal, a radar stream over a
WebSocket, and one action: engaging the kill switch. Nothing here can place an order or clear the kill switch.
"""

from quantradar.app.api.main import AppContext, create_app, serve

__all__ = ["AppContext", "create_app", "serve"]
