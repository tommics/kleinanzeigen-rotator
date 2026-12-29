#!/bin/bash
# Home Assistant legt options.json als root an. Alles dem unprivilegierten Benutzer übergeben,
# damit /opt/run.sh weder den Bot noch Chromium als root startet.
set -e
chown -R user:user /mnt/data
exec /bin/bash /opt/run.sh
