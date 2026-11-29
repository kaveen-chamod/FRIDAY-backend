#!/usr/bin/env python3
"""F.R.I.D.A.Y. Windows Local Workspace Agent Root Launcher.

Initiates outbound secure WebSocket connection from the owner's laptop to the
F.R.I.D.A.Y. Cloud Backend, enabling remote development and maintenance without
requiring public inbound ports or router port forwarding.
"""

import sys
from pathlib import Path

# Ensure repository root is on sys.path
_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from friday_workspace_agent.main import main

if __name__ == "__main__":
    sys.exit(main())
