FROM ghcr.io/second-hand-friends/kleinanzeigen-bot:latest

RUN apt-get update \
 && apt-get install --no-install-recommends -y python3 python3-yaml python3-pil \
 && rm -rf /var/lib/apt/lists/*

# Das Startskript des Bot-Images (/opt/run.sh) startet den virtuellen Bildschirm und danach
# /opt/kleinanzeigen-bot. An dessen Stelle tritt der Rotator, der den echten Bot bei Bedarf aufruft.
RUN mv /opt/kleinanzeigen-bot /opt/kleinanzeigen-bot-original
COPY start-rotator.sh /opt/kleinanzeigen-bot
COPY entry.sh rotator.py index.html /opt/rotator/
RUN chmod 755 /opt/kleinanzeigen-bot /opt/rotator/entry.sh

ENTRYPOINT ["/bin/bash", "/opt/rotator/entry.sh"]
