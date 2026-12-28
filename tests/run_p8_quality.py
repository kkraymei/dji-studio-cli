"""Quiet local P8 regression. Any incomplete run must remain visible."""
from pathlib import Path
import re
import shutil
import subprocess
import sys


def main():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            print(f"P8 requires {tool} on PATH", file=sys.stderr)
            return 2
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_p8_quality.py", "tests/test_p8_bitrate.py", "-q", "-rs",
         "--tb=short", "--color=no"],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if result.returncode or re.search(rb"\b[1-9]\d* skipped\b", result.stdout):
        sys.stderr.buffer.write(result.stdout)
        return result.returncode or 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
