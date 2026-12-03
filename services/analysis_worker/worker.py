from services.analysis_worker.processor import AnalysisProcessor
from services.messaging import WorkerCommand


def analysis_artifacts(processor: AnalysisProcessor, command: WorkerCommand) -> dict[str, str]:
    return {"analysis": processor.process(command)}
