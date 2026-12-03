# M2.2 environment and dependency evidence

Date — 2026-12-03. Starting revision `90b6c2de8f0a3120331f511ab43fd80995e97c6f`, clean and synchronized with `origin/main`. The evidence in this directory was collected with the M2.2 scaffold and documentation uncommitted. Synthetic infrastructure checks used temporary local credentials and the empty `therapy-sessions` bucket. No therapy inputs or external AI providers were used.

## Host and Docker before the build

`uname -sm && df -h . && command -v docker && docker --version && docker compose version && command -v uv && uv --version` — exit `0`. Selected output follows, with disk columns omitted.

```text
Darwin arm64
Filesystem      Size    Used   Avail Capacity
/dev/disk3s5   228Gi   185Gi    10Gi    95%
Docker version 29.9.3, build 5457199
Docker Compose version v5.7.0
uv 0.12.12 (Homebrew 2026-09-09 aarch64-apple-darwin)
```

`docker info --format 'os={{.OSType}} arch={{.Architecture}} cpus={{.NCPU}} memory_bytes={{.MemTotal}}' && docker system df` initially exited `1` because the sandbox denied Docker socket access. The authorized retry added `&& docker compose ls` and exited `0`.

```text
os=linux arch=aarch64 cpus=8 memory_bytes=4106539008
TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
Images          3         1         265.3MB   206MB (77%)
Containers      1         0         4.096kB   4.096kB (100%)
Local Volumes   1         1         89B       0B (0%)
Build Cache     0         0         0B        0B
```

## Registry manifests

For each selected tag, `docker buildx imagetools inspect "$image"` reported the manifest index digest. `docker buildx imagetools inspect --raw "$image"` and a JSON check verified an explicit `linux/arm64` entry. The four checks exited `0`. `linux/amd64` was also listed for each tag.

| Tag | Manifest index digest |
| --- | --- |
| `python:3.12.16-slim-bookworm` | `sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64` |
| `ghcr.io/astral-sh/uv:0.12.12` | `sha256:73d2665b478d8fa2de1cf105c6841f8e9cb6b09e568fc7700440c09f8fcd7ac4` |
| `rabbitmq:4.4.1-alpine` | `sha256:f25fbfbdb2754040e334ec6d6290a72d789027fadf7ee1702fadc7695cc90c77` |
| `chrislusf/seaweedfs:4.56` | `sha256:01e431db4f26c46be5c9a038e52931e7a067066b4d1fa3cbf08f720481f8466d` |

References for the images and setup include the [official Python image inventory](https://raw.githubusercontent.com/docker-library/official-images/master/library/python), [RabbitMQ image inventory](https://raw.githubusercontent.com/docker-library/official-images/master/library/rabbitmq), [SeaweedFS 4.56](https://github.com/seaweedfs/seaweedfs/releases/tag/4.56), [SeaweedFS mini setup](https://github.com/seaweedfs/seaweedfs/wiki/Quick-Start-with-weed-mini), [uv Docker guide](https://docs.astral.sh/uv/guides/integration/docker/), [Debian ARM64 FFmpeg](https://packages.debian.org/bookworm/arm64/ffmpeg), and [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).

## Dependency lock and install

The default uv cache could not be opened under the sandbox (`Operation not permitted`, exit `2`). An isolated temporary `UV_CACHE_DIR` resolved this. The first lock attempt with a host pin of `3.12.16` exited `2` with `No interpreter found for Python 3.12.16 in managed installations or search path`. The host `.python-version` now selects the `3.12` series. The Docker base retains its patch and digest pin.

`uv lock --default-index https://pypi.org/simple && uv sync --locked` with the temporary cache — exit `0`. Selected output follows. The complete package versions and artifact hashes are in [uv.lock](../../../uv.lock).

```text
Using CPython 3.12.14
Resolved 33 packages in 1.99s
Creating virtual environment at: .venv
Installed 31 packages in 68ms
 + boto3==1.44.18
 + fastapi==0.165.1
 + httpx==0.29.0
 + pika==1.5.1
 + pydantic==2.14.4
 + pytest==9.2.0
 + ruff==0.17.6
 + uvicorn==0.55.0
```
