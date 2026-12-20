# ---------------------------------------------------------------------------
#  Python image — serves both the control plane and the voice worker.
#  Which one runs is chosen by the compose command, so they share a layer cache.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS base

# Production unless told otherwise, so a container started without an .env
# refuses to serve instead of serving everyone.
ENV ENVIRONMENT=production \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# build-essential is needed to compile a few native wheels; dropped from the
# final image would require a multi-stage split that is not worth it here.
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential curl \
 && rm -rf /var/lib/apt/lists/*

# Dependencies first so source edits do not invalidate the install layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY core/ ./core/
COPY control_plane/ ./control_plane/
COPY worker/ ./worker/
COPY embedder/ ./embedder/
COPY scripts/ ./scripts/
# The control plane checks the schema revision at boot, and the `migrate` service
# upgrades it, so both processes need the migration chain.
COPY alembic.ini .
COPY migrations/ ./migrations/

# Recordings live here; mounted as a volume in compose.
RUN mkdir -p /app/data/recordings

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "control_plane.main:app", "--host", "0.0.0.0", "--port", "8000"]
