import os
import socket
from urllib.parse import urlsplit


def main() -> None:
    storage = urlsplit(os.environ["S3_ENDPOINT_URL"])
    endpoints = (
        (os.environ["RABBITMQ_HOST"], int(os.environ["RABBITMQ_PORT"])),
        (storage.hostname, storage.port or 80),
    )
    for endpoint in endpoints:
        with socket.create_connection(endpoint, timeout=2):
            pass


if __name__ == "__main__":
    main()
