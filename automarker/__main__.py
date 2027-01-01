import multiprocessing
import sys


def _announce() -> None:
    """Lets the installer notice that AutoMarker is running.  Windows removes the mutex with the process."""
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "AutoMarkerRunning")


def main() -> int:
    multiprocessing.freeze_support()
    _announce()
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        from automarker.cli import main as cli
        from automarker.config import DataFolderError
        try:
            return cli(sys.argv[2:])
        except DataFolderError as e:
            print(e, file=sys.stderr)
            return 2
    from automarker.ui.app import run
    return run()


if __name__ == "__main__":
    sys.exit(main())
