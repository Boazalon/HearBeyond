import os

from services.messaging import Stage
from services.provider_artifact import ExperimentBudget
from services.provider_http import provider_client, required_api_key
from services.session_api.storage import ArtifactStore
from services.transcription_worker.processor import TranscriptionProcessor
from services.transcription_worker.provider import DeepgramTranscription, MockTranscription
from services.worker_runtime import run_worker


def main() -> None:
    mode = os.environ.get("TRANSCRIPTION_PROVIDER", "mock")
    if mode == "mock":
        processor = TranscriptionProcessor(ArtifactStore.configured(), MockTranscription())
        run_worker(Stage.TRANSCRIPTION, processor.process)
        return
    if mode != "deepgram":
        raise SystemExit("TRANSCRIPTION_PROVIDER must be mock or deepgram")
    try:
        key = required_api_key("DEEPGRAM_API_KEY")
        experiment = ExperimentBudget.configured()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    with provider_client() as client:
        processor = TranscriptionProcessor(
            ArtifactStore.configured(), DeepgramTranscription(client, key), experiment=experiment
        )
        run_worker(Stage.TRANSCRIPTION, processor.process)


if __name__ == "__main__":
    main()
