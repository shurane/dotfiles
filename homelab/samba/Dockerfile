FROM ghcr.io/servercontainers/samba:latest

ARG SAMBA_VERSION=4.23.15-r0

RUN apk add --no-cache --upgrade \
    "samba=${SAMBA_VERSION}" \
    "samba-client=${SAMBA_VERSION}" \
    "samba-client-libs=${SAMBA_VERSION}" \
    "samba-common=${SAMBA_VERSION}" \
    "samba-common-server-libs=${SAMBA_VERSION}" \
    "samba-common-tools=${SAMBA_VERSION}" \
    "samba-libs=${SAMBA_VERSION}" \
    "samba-server=${SAMBA_VERSION}" \
    "samba-util-libs=${SAMBA_VERSION}" \
    && smbd --version | grep -F "${SAMBA_VERSION%-r*}"
