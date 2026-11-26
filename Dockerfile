# ── Stage 1: build the Tailwind stylesheet ───────────────────────────────
# Compiles static/src/input.css → static/css/app.css, purged against the
# templates. Keeps the Tailwind toolchain out of the Python runtime image.
FROM node:20-slim AS css
WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci || npm install
COPY tailwind.config.js ./
COPY static/src ./static/src
# Everything tailwind.config.js `content` scans: classes that appear only in
# JS (e.g. added with classList) or in Python form widgets are purged otherwise,
# and the production stylesheet silently differs from the committed one.
COPY templates ./templates
COPY static/js ./static/js
COPY apps ./apps
RUN npx tailwindcss -i ./static/src/input.css -o ./static/css/app.css --minify

# ── Stage 2: Python application (web, screening, beat) ───────────────────
# No playwright browser install here: it is only used by the verification
# worker (see target below).
FROM python:3.11-slim AS app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Tesseract reads CVs that arrive as scanned images or as pictures (PyMuPDF's
# built-in OCR calls it). Retried, because the Debian mirrors time out now and
# then; the check fails the build if the English model did not arrive.
RUN apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && test -f /usr/share/tesseract-ocr/5/tessdata/eng.traineddata
ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata
# One thread per OCR run: the screening worker runs several tasks at once, and
# Tesseract's own threading on top of that slows every one of them down.
ENV OMP_THREAD_LIMIT=1

# requirements.lock pins every package to the versions the tests passed with,
# so a build on another day cannot pull in an untested release.
COPY requirements.txt requirements.lock /app/
RUN pip install --upgrade pip && pip install -r requirements.txt -c requirements.lock

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app

COPY --chown=app:app . /app/

# Overwrite any committed CSS with the freshly compiled stylesheet.
COPY --chown=app:app --from=css /app/static/css/app.css /app/static/css/app.css

RUN mkdir -p /app/media /app/logs /app/staticfiles && chown app:app /app /app/media /app/logs /app/staticfiles

USER app

CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]

# ── Stage 3: Verification worker (Playwright/Chromium) ───────────────────
# Uses Microsoft's image so Chromium + OS libs ship preinstalled (no apt-get).
FROM mcr.microsoft.com/playwright/python:v1.60.0-noble AS verification

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt requirements.lock /app/
RUN pip install --upgrade pip && pip install -r requirements.txt -c requirements.lock

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app

COPY --chown=app:app . /app/

COPY --chown=app:app --from=css /app/static/css/app.css /app/static/css/app.css

RUN mkdir -p /app/media /app/logs /app/staticfiles && chown app:app /app /app/media /app/logs /app/staticfiles

USER app

CMD ["celery", "-A", "config", "worker", "-Q", "verification", "--concurrency=2", "-n", "verification@%h", "-l", "info"]
