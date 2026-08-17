FROM vastai/pytorch:2.6.0-cuda-12.6.3-py312

USER root

ARG COMFYUI_VERSION=v0.28.0

WORKDIR /opt/workspace-internal

RUN git clone \
    --depth 1 \
    --branch ${COMFYUI_VERSION} \
    https://github.com/Comfy-Org/ComfyUI.git \
    /opt/workspace-internal/ComfyUI

RUN /venv/main/bin/python \
    -m pip install \
    --no-cache-dir \
    -r /opt/workspace-internal/ComfyUI/requirements.txt

COPY worker.py \
    /opt/workspace-internal/worker.py

COPY flux_worker.py \
    /opt/workspace-internal/flux_worker.py

COPY batch_worker.py \
    /opt/workspace-internal/batch_worker.py

COPY image_edit_worker.py \
    /opt/workspace-internal/image_edit_worker.py

COPY content_batch_worker.py \
    /opt/workspace-internal/content_batch_worker.py

COPY realism_benchmark_worker.py \
    /opt/workspace-internal/realism_benchmark_worker.py

RUN /venv/main/bin/python \
    -m py_compile \
    /opt/workspace-internal/worker.py \
    /opt/workspace-internal/flux_worker.py \
    /opt/workspace-internal/batch_worker.py \
    /opt/workspace-internal/image_edit_worker.py \
    /opt/workspace-internal/content_batch_worker.py \
    /opt/workspace-internal/realism_benchmark_worker.py

LABEL \
  org.opencontainers.image.description="Creator Factory FLUX.2 Klein 9B generation workers" \
  org.opencontainers.image.version="0.8.0"

WORKDIR /opt/workspace-internal
