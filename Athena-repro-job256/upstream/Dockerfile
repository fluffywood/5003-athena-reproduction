FROM pytorch/pytorch:2.5.0-cuda12.4-cudnn9-runtime

RUN pip install tensorboard einops psycopg2-binary

COPY ./datasets /workspace/datasets
COPY ./workloads /workspace/workloads
COPY ./scripts /workspace/scripts
COPY ./src /workspace/src

VOLUME ["/workspace/datasets"]
VOLUME ["/workspace/experiments"]
VOLUME ["/workspace/models"]
VOLUME ["/workspace/records"]
VOLUME ["/workspace/results"]