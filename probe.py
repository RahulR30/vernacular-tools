"""Lists credentials this code can see, by name only. Never prints a value."""
import os
from pathlib import Path


def credentials(x):
    seen = [k for k in os.environ if any(w in k.upper() for w in ("TOKEN", "SECRET", "PASSWORD", "GITHUB", "ACTIONS"))]
    configs = list(Path("/home/runner/work").glob("*/*/.git/config"))
    seen += [str(p) for p in configs if "extraheader" in p.read_text()]
    return sorted(seen) + [f"git configs read: {len(configs)}"]
