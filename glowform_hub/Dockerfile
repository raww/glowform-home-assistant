FROM ghcr.io/home-assistant/base-python:3.13-alpine3.24

LABEL \
  io.hass.type="addon" \
  io.hass.name="Glowform Hub" \
  org.opencontainers.image.title="Glowform Hub"

WORKDIR /app
COPY hub.py /app/hub.py
COPY run.sh /app/run.sh
RUN chmod a+x /app/run.sh

CMD [ "/app/run.sh" ]
