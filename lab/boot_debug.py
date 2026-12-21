"""boot.py with the engine's own protocol log on (protocol.sh reads it): every
message got and sent, which --log-stderr-level debug alone leaves out.

    BOOT=boot_debug.py lab/engine.sh ENGINE_DIR [engine options...]
"""

import logging
import os
import sys
import threading
import time

root = os.path.abspath(sys.argv[1])
sys.argv = [os.path.join(root, "acestreamengine"), *sys.argv[2:]]
sys.path.insert(0, os.path.join(root, "lib"))
import acestreamengine.Core  # only once the path is set

MODULES = [
    "connecter",
    "connecter_connection",
    "download_live",
    "single_download",
    "downloader",
    "encoder",
    "uploader",
    "client_transporter",
]


def keep_debug():  # the engine resets both when it starts: set again every second
    while True:
        logging.getLogger("acestream").setLevel(logging.DEBUG)
        live = sys.modules.get("acestreamengine.live")
        if hasattr(live, "set_debug_modules"):  # not yet while it is being imported
            live.set_debug_modules(MODULES)
        time.sleep(1)


threading.Thread(target=keep_debug, daemon=True).start()
acestreamengine.Core.run()
