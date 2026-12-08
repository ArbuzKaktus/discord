FROM debian:trixie-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates cmake g++ git make zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

ARG RF24_VERSION=v1.6.2
RUN git clone --depth 1 --branch "${RF24_VERSION}" https://github.com/nRF24/RF24.git /opt/rf24-src \
    && cmake -S /opt/rf24-src -B /tmp/rf24-build \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/rf24 -DRF24_DRIVER=SPIDEV \
    && cmake --build /tmp/rf24-build --parallel \
    && cmake --install /tmp/rf24-build \
    && rm -rf /tmp/rf24-build

WORKDIR /workspace
