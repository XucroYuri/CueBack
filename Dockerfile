ARG PYTHON_REPOSITORY=mirror.gcr.io/library/python
FROM ${PYTHON_REPOSITORY}@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/var/lib/cueback

# Signed Debian snapshots pin FFmpeg and its package dependencies together.
RUN set -eu; \
    printf '%s\n' \
      'deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian/20261201T000000Z/ trixie main' \
      'deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://snapshot.debian.org/archive/debian-security/20261201T000000Z/ trixie-security main' \
      > /tmp/cueback-apt.list; \
    apt() { apt-get -o Dir::Etc::sourcelist=/tmp/cueback-apt.list -o Dir::Etc::sourceparts=- "$@"; }; \
    apt update; \
    apt install -y --no-install-recommends ffmpeg=7:7.1.5-0+deb13u1; \
    rm -rf /var/lib/apt/lists/* /tmp/cueback-apt.list

COPY deploy/docker/requirements.lock /tmp/cueback-requirements.lock
RUN python -m pip --isolated install --no-cache-dir --require-hashes --only-binary=:all: \
      --no-deps --index-url https://pypi.org/simple -r /tmp/cueback-requirements.lock \
    && python -c 'from litert_lm import EmbeddingEngine' \
    && rm /tmp/cueback-requirements.lock

RUN groupadd --gid 10001 cueback \
    && useradd --uid 10001 --gid 10001 --home-dir /var/lib/cueback --no-create-home cueback \
    && install -d -m 0750 -o cueback -g cueback /var/lib/cueback

WORKDIR /app
COPY cueback/*.py ./cueback/
COPY cueback/web/index.html cueback/web/app.js cueback/web/style.css ./cueback/web/
RUN chmod 0444 /app/cueback/*.py /app/cueback/web/*
USER 10001:10001
EXPOSE 8312/tcp
STOPSIGNAL SIGINT

ENTRYPOINT ["python", "-m", "cueback"]
CMD ["--help"]
