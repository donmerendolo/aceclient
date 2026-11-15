"""Start the official engine from its extracted folder with this Python (3.10):
what its own `acestreamengine` launcher does, without needing a libpython
installed system-wide.

    python boot.py ENGINE_DIR [engine options...]
"""

import os
import sys

root = os.path.abspath(sys.argv[1])
sys.argv = [os.path.join(root, "acestreamengine"), *sys.argv[2:]]
sys.path.insert(0, os.path.join(root, "lib"))
import acestreamengine.Core  # only once the path is set

acestreamengine.Core.run()
