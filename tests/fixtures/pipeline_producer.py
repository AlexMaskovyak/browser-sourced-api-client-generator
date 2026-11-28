"""Write supplied pipeline input, then exit with the requested process status."""

import sys
from pathlib import Path

payload_path, exit_code = sys.argv[1:]
sys.stdout.write(Path(payload_path).read_text())
sys.exit(int(exit_code))
