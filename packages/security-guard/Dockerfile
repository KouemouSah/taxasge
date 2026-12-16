# Vertex AI budget kill switch — stdlib only, no pip install.
# Base: python:3.12-slim, digest pinned 2026-12-16 (Dependabot docker updates it).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN useradd --system --uid 10001 guard
WORKDIR /app
COPY guard.py main.py ./
USER 10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "main.py"]
