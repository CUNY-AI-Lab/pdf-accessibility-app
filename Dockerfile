FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    UV_SYSTEM_CERTS=true

WORKDIR /app/backend

COPY scripts/check_ca_trust.py /usr/local/libexec/check_ca_trust.py

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        default-jre-headless \
        fontconfig \
        fonts-dejavu-core \
        fonts-liberation2 \
        fonts-urw-base35 \
        ghostscript \
        gnupg \
        poppler-utils \
        qpdf \
        tesseract-ocr \
        tesseract-ocr-eng \
        tesseract-ocr-spa \
        tesseract-ocr-fra \
        tesseract-ocr-deu \
        tesseract-ocr-chi-sim \
        tesseract-ocr-chi-tra \
        tesseract-ocr-rus \
        tesseract-ocr-ara \
        tesseract-ocr-kor \
        tesseract-ocr-ben \
        tesseract-ocr-pol \
        tesseract-ocr-heb \
        tesseract-ocr-yid \
        tesseract-ocr-hat \
        tesseract-ocr-hin \
        tesseract-ocr-ita \
        tesseract-ocr-por \
        tesseract-ocr-jpn \
        tini \
        unpaper \
        unzip \
        wget \
    && rm -rf /var/lib/apt/lists/*

# Remove the compromised emSign G3 trust path and its AAA cross-sign path from
# both the system CA bundle and OpenSSL's hashed CA directory.
RUN python /usr/local/libexec/check_ca_trust.py --remediate-system

ARG UV_VERSION=0.13.4
RUN python -m pip install --no-cache-dir \
        "pip @ https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70" \
    && python -m pip install --no-cache-dir "uv==${UV_VERSION}"
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --home-dir /home/app app
RUN mkdir -p \
        /app/data/uploads \
        /app/data/processing \
        /app/data/output \
        /home/app/.cache \
    && chown -R app:app /app/data /home/app

COPY scripts/install_verapdf.sh scripts/verapdf-auto-install.xml /tmp/verapdf/
RUN bash /tmp/verapdf/install_verapdf.sh && rm -rf /tmp/verapdf

COPY backend/pyproject.toml backend/uv.lock backend/README.md ./
RUN UV_CACHE_DIR=/tmp/uv-cache uv sync --frozen --no-dev --no-install-project \
    && rm -rf /tmp/uv-cache

COPY backend/app /app/backend/app

RUN mkdir -p /app/data/uploads /app/data/processing /app/data/output /home/app/.cache \
    && chown -R app:app /app/data /home/app

RUN /app/backend/.venv/bin/python /usr/local/libexec/check_ca_trust.py

# Without this, every worker thread that handles a long PDF keeps about 1 GB.
ENV MALLOC_ARENA_MAX=2
ENV PATH="/app/backend/.venv/bin:${PATH}" \
    RUNNER_ALIVE_FILE=/tmp/runner-alive \
    HOME=/home/app \
    XDG_CACHE_HOME=/home/app/.cache

USER app

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD find "$RUNNER_ALIVE_FILE" -mmin -3 | grep -q .

ENTRYPOINT ["tini", "--"]

CMD ["python", "-m", "app.runner"]
