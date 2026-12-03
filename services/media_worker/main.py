from services.media_worker.processor import MediaProcessor
from services.messaging import Stage
from services.session_api.storage import ArtifactStore
from services.worker_runtime import run_worker


def main() -> None:
    run_worker(Stage.MEDIA, MediaProcessor(ArtifactStore.configured()).process)


if __name__ == "__main__":
    main()
