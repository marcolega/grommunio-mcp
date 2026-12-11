FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Rome

# bsdtar: archivi 7z, rar, cab, iso; antiword/catdoc: vecchi .doc e .ppt
RUN apt-get update \
 && apt-get install -y --no-install-recommends libarchive-tools antiword catdoc \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10090 --no-create-home app
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY server.py documents.py ./

USER app
EXPOSE 8090
HEALTHCHECK --interval=60s --timeout=5s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health')"
CMD ["python", "server.py"]
