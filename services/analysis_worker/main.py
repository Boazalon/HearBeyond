import os
from functools import partial

from services.analysis_worker.analyzer import MockAnalyzer
from services.analysis_worker.contracts import OpenRouterProvenance
from services.analysis_worker.openrouter import (
    DEFAULT_ENDPOINT,
    DEFAULT_MODEL,
    PROMPT_VERSION,
    OpenRouterAnalyzer,
)
from services.analysis_worker.processor import AnalysisProcessor
from services.analysis_worker.worker import analysis_artifacts
from services.messaging import Stage
from services.provider_artifact import ExperimentBudget
from services.provider_http import provider_client, required_api_key
from services.session_api.storage import ArtifactStore
from services.worker_runtime import run_worker


def main() -> None:
    mode = os.environ.get("ANALYSIS_PROVIDER", "mock")
    prompt_addendum = os.environ.get("ANALYSIS_PROMPT_ADDENDUM", "")
    if mode == "mock":
        processor = AnalysisProcessor(
            ArtifactStore.configured(), MockAnalyzer(prompt_addendum=prompt_addendum)
        )
        run_worker(Stage.ANALYSIS, partial(analysis_artifacts, processor))
        return
    if mode != "openrouter":
        raise SystemExit("ANALYSIS_PROVIDER must be mock or openrouter")
    try:
        key = required_api_key("OPENROUTER_API_KEY")
        experiment = ExperimentBudget.configured()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    with provider_client() as client:
        try:
            provenance = OpenRouterProvenance(
                model=os.environ.get("OPENROUTER_MODEL", DEFAULT_MODEL),
                endpoint=os.environ.get("OPENROUTER_ENDPOINT", DEFAULT_ENDPOINT),
                prompt_version=PROMPT_VERSION,
            )
            analyzer = OpenRouterAnalyzer(client, key, provenance, prompt_addendum=prompt_addendum)
        except ValueError:
            raise SystemExit(
                "Set a specific OPENROUTER_MODEL and valid OPENROUTER_ENDPOINT"
            ) from None
        processor = AnalysisProcessor(
            ArtifactStore.configured(), analyzer, provenance=provenance, experiment=experiment
        )
        run_worker(Stage.ANALYSIS, partial(analysis_artifacts, processor))


if __name__ == "__main__":
    main()
