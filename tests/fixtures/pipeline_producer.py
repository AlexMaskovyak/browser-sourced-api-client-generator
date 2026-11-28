"""Write supplied pipeline input, then exit with the requested process status."""

from pathlib import Path
import sys


payload_path, exit_code = sys.argv[1:]
sys.stdout.write(Path(payload_path).read_text())
sys.exit(int(exit_code))
