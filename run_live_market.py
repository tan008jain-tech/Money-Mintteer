from __future__ import annotations

import sys
from money_mintter.main import main


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.append("--session")
    sys.exit(main())
