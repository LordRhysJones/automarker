"""Entry point of the packaged program."""
import multiprocessing
import os
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    if "automarker-cli" in os.path.basename(sys.executable).lower():
        sys.argv.insert(1, "--cli")
    from automarker.__main__ import main
    sys.exit(main())
