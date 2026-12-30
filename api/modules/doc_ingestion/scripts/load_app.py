"""A minimal app with only the ingestion router, so the load test does not need the model weights of other modules."""

from common import REPO  # noqa: F401  (puts api/ on sys.path)
from fastapi import FastAPI
from modules.doc_ingestion.router import router

app = FastAPI()
app.include_router(router, prefix="/api/v1")
