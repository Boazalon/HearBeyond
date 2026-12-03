import signal
from threading import Event


def run_placeholder(service_name: str) -> None:
    shutdown = Event()

    def stop(_signum: int, _frame: object) -> None:
        shutdown.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"{service_name} scaffold ready (startup placeholder)", flush=True)
    shutdown.wait()
