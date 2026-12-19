FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends strongswan-charon strongswan-swanctl libcharon-extra-plugins libcharon-extauth-plugins libstrongswan-extra-plugins libstrongswan-standard-plugins iproute2 nftables openssl python3 \
    && rm -rf /var/lib/apt/lists/*
