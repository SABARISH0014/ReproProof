"""Check CPU and process APIs of the project's pinned dependency."""

import os

import psutil


def main() -> None:
    cpus = psutil.cpu_count()
    if cpus is None or cpus < 1 or psutil.Process().pid != os.getpid():
        raise ValueError("CPU or process check failed.")
    print('{"ok":true}')


if __name__ == "__main__":
    main()
