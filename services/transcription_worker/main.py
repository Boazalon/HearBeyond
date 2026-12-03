from services.messaging import Stage
from services.session_api.storage import ArtifactStore
from services.transcription_worker.processor import TranscriptionProcessor
from services.transcription_worker.provider import MockTranscription
from services.worker_runtime import run_worker


def main() -> None:
    processor = TranscriptionProcessor(ArtifactStore.configured(), MockTranscription())
    run_worker(Stage.TRANSCRIPTION, processor.process)


if __name__ == "__main__":
    main()
