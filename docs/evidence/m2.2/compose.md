# M2.2 Docker build, startup, and resources

Date — 2026-12-03. Baseline `90b6c2d` plus uncommitted M2.2 files. See the [environment record](environment.md) for the full revision, image digests, and initial measurements. `COMPOSE_ENV_FILES` pointed to an owner-readable temporary credentials file outside the repository. The evidence includes selected output with transient progress and unrelated fields omitted.

## Configuration and build

`docker compose config --quiet && docker compose config --services` — exit `0`.

```text
rabbitmq
seaweedfs
media-worker
session-api
transcription-worker
analysis-worker
```

`docker compose --progress plain build` — exit `0`. The shared dependency layer installed 25 runtime packages. BuildKit reused the environment setup across images. The media image's Debian package installation reported ARM64 packages and FFmpeg.

```text
#18 8.445 Installed 25 packages in 149ms
#23 [analysis-worker dependencies 5/5] RUN uv sync --locked --no-dev --no-cache --no-python-downloads
#23 CACHED
#25 [session-api dependencies 5/5] RUN uv sync --locked --no-dev --no-cache --no-python-downloads
#25 CACHED
#41 28.54 Setting up ffmpeg (7:5.1.9-0+deb12u1) ...
Image therapy-session-explorer-analysis-worker Built
Image therapy-session-explorer-media-worker Built
Image therapy-session-explorer-session-api Built
Image therapy-session-explorer-transcription-worker Built
```

## Startup and readiness

`docker compose --progress plain up --build -d --wait --wait-timeout 150` — exit `0`. Compose created the private backend and local-access networks and three named volumes. RabbitMQ and SeaweedFS became healthy before the application containers started.

```text
Volume therapy-session-explorer_session-data Created
Volume therapy-session-explorer_rabbitmq-data Created
Volume therapy-session-explorer_seaweedfs-data Created
Container therapy-session-explorer-seaweedfs-1 Healthy
Container therapy-session-explorer-rabbitmq-1 Healthy
Container therapy-session-explorer-media-worker-1 Healthy
Container therapy-session-explorer-transcription-worker-1 Healthy
Container therapy-session-explorer-analysis-worker-1 Healthy
Container therapy-session-explorer-session-api-1 Healthy
```

`docker compose ps --all` immediately after startup — exit `0`. Selected columns are shown. Unpublished image ports are shown as Compose reported them.

```text
SERVICE                STATUS                    PORTS
analysis-worker        Up 6 seconds (healthy)
media-worker           Up 6 seconds (healthy)
rabbitmq               Up 14 seconds (healthy)   4369/tcp, 5671-5672/tcp, 15691-15692/tcp, 25672/tcp
seaweedfs              Up 15 seconds (healthy)   127.0.0.1:8333->8333/tcp
session-api            Up 6 seconds (healthy)    127.0.0.1:8000->8000/tcp
transcription-worker   Up 6 seconds (healthy)
```

## Disk, image size, and memory

`df -h .` samples on the host showed 10 GiB free at inspection, 8.9 GiB before the image build, 8.7 GiB during the build, 6.3 GiB after the build, and 4.3 GiB after startup and smoke tests. These are system-wide readings. No storage error or prune occurred.

`docker compose images` — exit `0`. Selected image columns follow. Sizes are per image as displayed by Compose and include shared layers.

```text
CONTAINER                                         PLATFORM            SIZE
therapy-session-explorer-analysis-worker-1        linux/arm64         281MB
therapy-session-explorer-media-worker-1           linux/arm64         835MB
therapy-session-explorer-rabbitmq-1               linux/arm64/v8      271MB
therapy-session-explorer-seaweedfs-1              linux/arm64         1.07GB
therapy-session-explorer-session-api-1            linux/arm64         281MB
therapy-session-explorer-transcription-worker-1   linux/arm64         281MB
```

`docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}' $(docker compose ps -q)` — exit `0`. This is a single idle sample after the smoke run, about 250 MiB summed across these containers. `sysctl -n hw.memsize` returned `8589934592` bytes on the host.

```text
therapy-session-explorer-analysis-worker-1       9.875MiB / 3.825GiB    0.25%
therapy-session-explorer-media-worker-1          10.4MiB / 3.825GiB     0.27%
therapy-session-explorer-rabbitmq-1              97.16MiB / 3.825GiB    2.48%
therapy-session-explorer-seaweedfs-1             79.6MiB / 3.825GiB     2.03%
therapy-session-explorer-session-api-1           42.55MiB / 3.825GiB    1.09%
therapy-session-explorer-transcription-worker-1  10.01MiB / 3.825GiB    0.26%
```

`docker system df` — exit `0`. This snapshot covers the whole engine.

```text
TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
Images          9         7         2.437GB   206MB (8%)
Containers      7         6         208.9kB   4.096kB (1%)
Local Volumes   4         4         213.9kB   0B (0%)
Build Cache     28        0         999.4MB   718MB
```
