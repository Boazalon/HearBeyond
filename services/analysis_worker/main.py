import logging
import os
import signal
from threading import Event

from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.processor import AnalysisProcessor
from services.analysis_worker.worker import AnalysisWorker
from services.broker import Queues, broker_parameters
from services.session_api.storage import ArtifactStore


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    stopping = Event()

    def request_stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    parameters = broker_parameters()
    parameters.connection_attempts = 1
    queues = Queues(namespace=os.environ.get("RABBITMQ_NAMESPACE", "therapy"))
    processor = AnalysisProcessor(ArtifactStore.configured(), MockAnalyzer())
    try:
        AnalysisWorker(processor, queues).run(parameters, stopping)
    except Exception:
        logging.getLogger(__name__).error("Mock analysis worker stopped unexpectedly")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
