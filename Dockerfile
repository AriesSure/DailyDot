# ── Build stage ──────────────────────────────────────────────
FROM python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535 AS builder

WORKDIR /app

# Install build dependencies for sentence-transformers/torch
RUN sed -i 's|^URIs: http://deb.debian.org/|URIs: https://deb.debian.org/|' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints-cpu-py311.txt ./
RUN pip install --no-cache-dir --user --index-url https://pypi.org/simple \
    --find-links https://download.pytorch.org/whl/cpu/torch/ \
    -r requirements.txt -c constraints-cpu-py311.txt

# ── Runtime stage ───────────────────────────────────────────
FROM python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535

WORKDIR /app

COPY --from=builder /root/.local /root/.local
ENV PATH=/root/.local/bin:$PATH

COPY . .

# The complete fixed-revision cache is part of the runtime image.
ENV HF_HOME=/opt/dailydot/huggingface
# Pre-download the sentence-transformers model for faster cold start
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', revision='e8f8c211226b894fcb81acc59f3b34ba3efd5f42', trust_remote_code=False)"

EXPOSE 5000

# Health check
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:5000/')" || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--timeout", "120", "app:app"]
