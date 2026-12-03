from functools import partial

from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.processor import AnalysisProcessor
from services.analysis_worker.worker import analysis_artifacts
from services.messaging import Stage
from services.session_api.storage import ArtifactStore
from services.worker_runtime import run_worker


def main() -> None:
    processor = AnalysisProcessor(ArtifactStore.configured(), MockAnalyzer())
    run_worker(Stage.ANALYSIS, partial(analysis_artifacts, processor))


if __name__ == "__main__":
    main()
