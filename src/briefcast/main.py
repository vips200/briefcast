"""FastAPI entry point. Only a health check for now; features come later."""

from fastapi import FastAPI

from briefcast import __version__

app = FastAPI(title="Briefcast", version=__version__)


@app.get("/health")
def health() -> dict:
    """Lets you (or a load balancer) check the server is up."""
    return {"status": "ok", "version": __version__}
