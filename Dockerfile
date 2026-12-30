# Python 3.12.15; pinned by digest, bump via PR after the 7-day soak
FROM python:3.12-slim@sha256:dddfd7e07f9d15aeeca61529320492139d21cac7f0070c00609243e51e4e0016

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libffi-dev && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/

RUN mkdir -p app/data

ARG APP_VERSION=dev
ARG APP_REVISION=dev
ENV APP_VERSION=${APP_VERSION}
ENV APP_REVISION=${APP_REVISION}

LABEL org.opencontainers.image.source="https://github.com/TimMonks/punta-scraper" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${APP_REVISION}"

EXPOSE 8099

CMD ["python", "-m", "app.main"]
