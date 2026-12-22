# Manifest Pressure with its complete set of tools, for any computer or server that runs Linux containers
# (Windows, macOS and Linux; Intel/AMD and ARM64). Nothing is downloaded when a video is compressed.
#
#   docker build -t manifest-pressure:8.6.0 .
#
# The launchers (manifest-pressure.bat, manifest-pressure.sh) build or load the image by themselves.

# This ffmpeg carries the drivers for the graphics processors of Intel and AMD, and can use NVIDIA's, which the
# host hands in. A fully static ffmpeg cannot load any driver. SVT-AV1 is the 4.3.0 of the published measurements.
FROM python:3.12-slim-trixie AS ffmpeg
ARG TARGETARCH
COPY docker/fetch_ffmpeg.py /
# The cache keeps what was already downloaded: after a broken connection the next build goes on from there.
RUN --mount=type=cache,target=/cache python /fetch_ffmpeg.py ${TARGETARCH:-$(dpkg --print-architecture)} /cache /ffmpeg.deb

# YouTube's download challenges need a JavaScript runtime.
FROM denoland/deno:bin-2.9.9 AS deno

FROM python:3.12-slim-trixie
RUN --mount=type=bind,from=ffmpeg,source=/ffmpeg.deb,target=/tmp/ffmpeg.deb \
    --mount=type=cache,target=/var/cache/apt --mount=type=cache,target=/var/lib/apt/lists \
    apt-get -o Acquire::Retries=20 update \
 && apt-get -o Acquire::Retries=20 install -y --no-install-recommends /tmp/ffmpeg.deb \
 && ln -s /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/lib/jellyfin-ffmpeg/ffprobe /usr/local/bin/
COPY --from=deno /deno /usr/local/bin/

COPY docker/requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install --no-compile --retries 20 --timeout 60 -r /tmp/requirements.txt

COPY pyproject.toml README.md LICENSE /src/
COPY manifest_pressure /src/manifest_pressure
# --no-deps: the packages above replace the desktop ones (OpenCV without its window system).
RUN pip install --no-cache-dir --no-deps /src \
 && rm -rf /src /tmp/requirements.txt \
 && mkdir -p /data/.manifest_pressure /data/Desktop \
 && chmod -R 1777 /data

# Any user id may run it: results then belong to the person who started it, not to root.
# NVIDIA_DRIVER_CAPABILITIES: which parts of its driver the host hands in when the container is given the card.
ENV HOME=/data MANIFEST_PRESSURE_CONTAINER=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    NVIDIA_DRIVER_CAPABILITIES=compute,video,utility \
    DENO_DIR=/tmp/deno DENO_NO_UPDATE_CHECK=1 XDG_CACHE_HOME=/tmp/cache LANG=C.UTF-8
USER 1000:1000
WORKDIR /data
CMD ["mfpc"]
