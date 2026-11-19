ARG PYTORCH_IMAGE=pytorch/pytorch:2.5.0-cuda12.4-cudnn9-runtime
FROM ${PYTORCH_IMAGE}

WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1

RUN python -m pip install --no-cache-dir \
    'numpy>=1.26,<3' einops==0.8.1 psycopg2-binary==2.9.10 tqdm==4.67.1
