from services.analysis_worker.processor import AnalysisProcessor
from services.messaging import WorkerCommand
from services.worker_runtime import WorkResult


def analysis_artifacts(
    processor: AnalysisProcessor, command: WorkerCommand
) -> dict[str, str] | WorkResult:
    if command.cache_scope is not None:
        return processor.process_delivery(command)
    return {"analysis": processor.process(command)}
