# Vertex AI budget kill switch — stdlib only, no pip install.
# Base: python:3.12-slim, digest pinned 2026-12-16 (Dependabot docker updates it).
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
RUN useradd --system --uid 10001 guard
WORKDIR /app
COPY guard.py main.py ./
USER 10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "main.py"]
