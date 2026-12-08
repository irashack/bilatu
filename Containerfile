# Bilatu: one small Python image, multi-arch through the base image.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m pip install --no-cache-dir --prefix=/install ".[rerank]"

# The reranker's model: cross-encoder/ms-marco-MiniLM-L6-v2 (Apache-2.0), int8 ONNX for the
# platform's CPU, at a pinned commit and checked against its published sha256.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS model
ARG TARGETARCH
ARG HF=https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2/resolve/233902d25c440f23af6f7d6e94d2946bac0bee0a
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
      arm64) f=model_qint8_arm64.onnx; sum=3573b6b9593cb2f75987a31815d409ca3dd8808629118fd20451bb1a5d90cec7 ;; \
      *)     f=model_quint8_avx2.onnx; sum=c80a8b34256ea453093d612e3ac48d3d965a0c0a48c7906709af8b8e28461bf9 ;; \
    esac; \
    d=/opt/bilatu/models/ms-marco-MiniLM-L6-v2; mkdir -p "$d"; \
    python - "$HF" "$f" "$sum" "$d" <<'PY'
import hashlib, sys, urllib.request
base, name, want, out = sys.argv[1:]
def get(path, dest):
    with urllib.request.urlopen(f"{base}/{path}", timeout=300) as r, open(dest, "wb") as f:
        f.write(r.read())
get(f"onnx/{name}", f"{out}/model.onnx")
got = hashlib.sha256(open(f"{out}/model.onnx", "rb").read()).hexdigest()
if got != want:
    sys.exit(f"{name}: sha256 {got}, expected {want}")
for path in ("tokenizer.json", "config.json"):
    get(path, f"{out}/{path}")
PY

FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG BILATU_BUILD=dev
LABEL org.opencontainers.image.title="bilatu" \
      org.opencontainers.image.description="Search, fetch and browse for agents and apps" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${BILATU_BUILD}"
# OCR for scanned PDFs: poppler renders pages, tesseract (English) reads them (`bilatu ocr-check`).
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /install /usr/local
COPY --from=model /opt/bilatu/models /opt/bilatu/models
COPY LICENSE README.md /app/
# onnxruntime's 1DS telemetry uploads to Microsoft unless this is set.
ENV PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["bilatu"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
