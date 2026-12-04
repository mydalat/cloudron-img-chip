# img.chip for Cloudron: FastAPI + React app that strips AI watermarks and metadata with remove-ai-watermarks.
# cloudron/base 5.1.0 is Ubuntu 24.04 with Python 3.12 and python3-venv; pinned by digest.
# No secret is ever passed to this build: S3 keys arrive at runtime through `cloudron env set`.

FROM docker.io/cloudron/base:5.1.0@sha256:1c0666c9abe9e2090d33686826d4e97769b799124573118d41e0d7485135748e

LABEL org.opencontainers.image.source=https://github.com/mydalat/cloudron-img-chip

ENV VENV=/app/code/venv \
    HF_HOME=/app/code/models \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Build gate: the interpreter must be the one the library was measured on.
RUN python3 --version | grep -F 'Python 3.12.'

# The Cloudron base normally supplies both binaries and their matching shared libraries.
RUN if [ ! -x /usr/bin/ffmpeg ] || [ ! -x /usr/bin/ffprobe ]; then \
        apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*; \
    fi \
 && /usr/bin/ffmpeg -version >/dev/null \
 && /usr/bin/ffprobe -version >/dev/null

COPY server/requirements.lock /app/code/server/requirements.lock
RUN python3 -m venv "${VENV}" \
 && "${VENV}/bin/pip" install --no-cache-dir --no-deps -r /app/code/server/requirements.lock \
 && "${VENV}/bin/pip" check

# MI-GAN model fetched at build time so the running app never calls Hugging Face; a network failure fails the build.
RUN HF_HUB_OFFLINE=0 "${VENV}/bin/python" -c "from remove_ai_watermarks.region_eraser import _MIGAN_REPO, _MIGAN_FILE; from huggingface_hub import hf_hub_download; print(hf_hub_download(_MIGAN_REPO, _MIGAN_FILE))" \
 && "${VENV}/bin/python" -c "from remove_ai_watermarks.region_eraser import _MIGAN_REPO, _MIGAN_FILE; from huggingface_hub import hf_hub_download; import onnxruntime; onnxruntime.InferenceSession(hf_hub_download(_MIGAN_REPO, _MIGAN_FILE), providers=['CPUExecutionProvider'])" \
 && chmod -R a+rX "${HF_HOME}"

COPY server /app/code/server
COPY web/dist /app/code/web
COPY start.sh cleanup-tmp.sh env.sh.template /app/pkg/
RUN chmod 0755 /app/pkg/start.sh /app/pkg/cleanup-tmp.sh

# CMD, never ENTRYPOINT: keeps Cloudron debug mode usable.
CMD [ "/app/pkg/start.sh" ]
