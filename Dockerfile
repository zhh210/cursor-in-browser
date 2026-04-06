FROM ghcr.io/linuxserver/baseimage-kasmvnc:debianbookworm

LABEL maintainer="arfo_dublo@boards.digital" \
      org.opencontainers.image.authors="arfo_dublo@boards.digital" \
      org.opencontainers.image.source="https://github.com/Arfo-du-blo/cursor-in-browser/" \
      org.opencontainers.image.title="Cursor in browser" \
      org.opencontainers.image.description="Cursor container image allowing access via web browser"

# Set display
ENV DISPLAY=:1

# Update and install necessary packages
RUN echo "**** install packages ****" && \
    apt-get update && \
    apt-get install -y --no-install-recommends curl fuse python3.11-venv libfuse2 python3-xdg libgtk-3-0 libnotify4 libatspi2.0-0 libsecret-1-0 libnss3 desktop-file-utils fonts-noto-color-emoji git ssh-askpass jq && \
    apt-get autoclean && rm -rf /var/lib/apt/lists/* /var/tmp/* /tmp/*

# Install Google Cloud SDK (includes gcloud, gsutil) and kubectl
RUN echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" | tee /etc/apt/sources.list.d/google-cloud-sdk.list && \
    curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg && \
    apt-get update && \
    apt-get install -y --no-install-recommends google-cloud-cli google-cloud-cli-gke-gcloud-auth-plugin kubectl && \
    apt-get autoclean && rm -rf /var/lib/apt/lists/* /var/tmp/* /tmp/*

# Environment variables
ENV CUSTOM_USER="cursor" \
    HOME="/home/cursor"

# Download the latest Cursor AppImage by querying the release API
RUN CURSOR_DOWNLOAD_URL=$(curl -fsSL "https://www.cursor.com/api/download?platform=linux-x64&releaseTrack=stable" | jq -r '.downloadUrl') && \
    CURSOR_VERSION=$(curl -fsSL "https://www.cursor.com/api/download?platform=linux-x64&releaseTrack=stable" | jq -r '.version') && \
    echo "Installing Cursor ${CURSOR_VERSION} from ${CURSOR_DOWNLOAD_URL}" && \
    mkdir -p /home/${CUSTOM_USER}/.local/bin && \
    curl --location --output /home/${CUSTOM_USER}/.local/bin/Cursor.AppImage "${CURSOR_DOWNLOAD_URL}" && \
    chmod a+x /home/${CUSTOM_USER}/.local/bin/Cursor.AppImage && \
    echo "${CURSOR_VERSION}" > /cursor_version.txt && \
    printf "#!/bin/sh\nexec /home/${CUSTOM_USER}/.local/bin/Cursor.AppImage --appimage-extract-and-run --no-sandbox --disable-gpu --no-xshm --disable-dev-shm-usage --disable-software-rasterizer\n" > /usr/local/bin/cursor-app && \
    chmod +x /usr/local/bin/cursor-app

ENV CUSTOM_PORT="8080" \
    CUSTOM_HTTPS_PORT="8443" \
    PASSWORD="" \
    SUBFOLDER="" \
    TITLE="Cursor" \
    FM_HOME="/home/${CUSTOM_USER}/workspace"

# Add local files and Cursor icon
COPY root/ /
COPY cursor_icon.png /cursor_icon.png

# Expose ports and volumes
EXPOSE 8080 8443
VOLUME ["/home/${CUSTOM_USER}/.config", "/home/${CUSTOM_USER}/workspace"]
WORKDIR /home/${CUSTOM_USER}/workspace
