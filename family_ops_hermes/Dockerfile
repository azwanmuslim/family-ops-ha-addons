ARG BUILD_VERSION=dev
ARG BUILD_ARCH=amd64
FROM nousresearch/hermes-agent:v2026.5.7

ARG BUILD_VERSION
ARG BUILD_ARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl nginx \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/nginx

# Local, CPU-light still-image processing; no cloud camera upload.
RUN (uv pip install --python /opt/hermes/.venv/bin/python Pillow==12.0.0 \
     || /opt/hermes/.venv/bin/python -m pip install --no-cache-dir Pillow==12.0.0) \
    && /opt/hermes/.venv/bin/python -c 'from PIL import Image; print("Gate Advisor Pillow ready")'

ARG TARGETARCH
RUN ARCH=$(echo ${TARGETARCH:-$(dpkg --print-architecture)} | sed 's|arm64|aarch64|;s|amd64|x86_64|') \
    && curl -fsSL "https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.${ARCH}" -o /usr/local/bin/ttyd \
    && chmod +x /usr/local/bin/ttyd

LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="${BUILD_ARCH}"

ENV HERMES_HOME=/data

COPY ingress.conf /etc/nginx/nginx.conf
COPY landing.html /usr/share/nginx/html/index.html
COPY ha-ingress-websocket.js /usr/share/nginx/html/ha-ingress-websocket.js
COPY addon-run.sh /addon-run.sh
COPY codex-direct-check.py /codex-direct-check.py
COPY codex-provider-probe-v4.py /codex-provider-probe-v4.py
COPY codex-model-discovery-v5.py /codex-model-discovery-v5.py
COPY ha-telegram-bridge.py /ha-telegram-bridge.py
COPY ha_home_capabilities.py /ha_home_capabilities.py
COPY ha_gate_advisor.py /ha_gate_advisor.py
COPY ha_porch_vision.py /ha_porch_vision.py
COPY ha_porch_dataset.py /ha_porch_dataset.py
COPY ha_porch_review.py /ha_porch_review.py
COPY porch-review.html /usr/share/nginx/html/porch-review.html
COPY ha_gate_dataset.py /ha_gate_dataset.py
COPY ha_gate_structure.py /ha_gate_structure.py
COPY ha_gate_shadow.py /ha_gate_shadow.py
COPY ha_gate_review.py /ha_gate_review.py
COPY gate-review.html /usr/share/nginx/html/gate-review.html
COPY run.sh /run.sh
RUN chmod a+x /run.sh /addon-run.sh

ENTRYPOINT ["/run.sh"]
