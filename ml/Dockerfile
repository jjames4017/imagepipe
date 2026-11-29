# imagepipe-ml: SigLIP 2 image fingerprints and classification for ImagePipe phase 3 (NVIDIA GPU).
# CUDA 12.8 / PyTorch 2.7+ so Blackwell cards (RTX 50xx, e.g. the 5060 Ti) are supported.
FROM pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime

LABEL org.opencontainers.image.title="imagepipe-ml" \
      org.opencontainers.image.description="GPU helper for ImagePipe phase 3 (SigLIP 2)" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"

RUN pip install --no-cache-dir "transformers>=4.49" "sentencepiece" "protobuf" "Pillow>=10"

WORKDIR /app
COPY server.py ./

ENV HF_HOME=/models \
    MODEL=google/siglip2-so400m-patch16-384 \
    PORT=8030 \
    PYTHONUNBUFFERED=1

EXPOSE 8030
CMD ["python", "server.py"]
