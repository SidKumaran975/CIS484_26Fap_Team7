"""Find pip-installed Linux CUDA libraries without importing CUDA or the app.

Run this file with the speech-to-text interpreter. Its output can be prepended
to LD_LIBRARY_PATH *before* starting a Python process that uses CTranslate2.
"""
import os
from pathlib import Path
import site
import sys
import sysconfig


def library_paths() -> list[str]:
    if sys.platform != "linux":
        return []
    roots = [sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]
    roots.extend(site.getsitepackages())
    if site.ENABLE_USER_SITE:
        roots.append(site.getusersitepackages())
    paths = []
    for root in roots:
        if not root:
            continue
        for package in ("cublas", "cudnn"):
            directory = Path(root) / "nvidia" / package / "lib"
            value = str(directory.resolve())
            if directory.is_dir() and value not in paths:
                paths.append(value)
    return paths


if __name__ == "__main__":
    print(os.pathsep.join(library_paths()))
