from collections.abc import Callable

from pydantic import ValidationError

from services.analysis_worker.analyzer import Analyzer
from services.analysis_worker.contracts import (
    CANDIDATE_SCHEMA_VERSION,
    RESULT_SCHEMA_VERSION,
    VALIDATOR_VERSION,
    AnalysisResult,
    LegacyAnalysisResult,
    OpenRouterProvenance,
    result_key,
)
from services.analysis_worker.evidence import citation_problem, validate_analysis
from services.artifact_cache import ArtifactCache, fingerprint
from services.messaging import Stage, WorkerCommand
from services.provider_artifact import (
    CacheReceipt,
    ExperimentBudget,
    ensure_cached_provider_artifact,
    ensure_provider_artifact,
)
from services.provider_http import InvalidProviderResponse
from services.session_api.contracts import SpeakerRoles, StoredTranscript
from services.session_api.storage import ArtifactMissing, ArtifactStore, InvalidArtifact
from services.telemetry import span
from services.worker_runtime import InvalidWorkInput, WorkResult


def _serialize_result(result: AnalysisResult) -> bytes:
    return result.model_dump_json(exclude_none=True).encode()


class AnalysisProcessor:
    def __init__(
        self,
        storage: ArtifactStore,
        analyzer: Analyzer,
        *,
        provenance: OpenRouterProvenance | None = None,
        experiment: ExperimentBudget | None = None,
    ):
        self.storage = storage
        self.analyzer = analyzer
        self.provenance = provenance
        self.experiment = experiment

    def process(self, command: WorkerCommand) -> str:
        return self.process_delivery(command).artifacts["analysis"]

    def process_delivery(self, command: WorkerCommand) -> WorkResult:
        mock_key = result_key(command.job_id, command.stage_revision)
        live_key = result_key(command.job_id, command.stage_revision, "openrouter")
        legacy_key = mock_key.removesuffix("mock-v2.json") + "mock-v1.json"
        key, alternate = (mock_key, live_key) if self.provenance is None else (live_key, mock_key)
        for existing, contract in ((legacy_key, LegacyAnalysisResult), (alternate, AnalysisResult)):
            try:
                body, metadata = self.storage.get_json_with_metadata(existing)
                self._validate_result(body, contract)
            except ArtifactMissing:
                continue
            except InvalidArtifact:
                raise InvalidWorkInput("The stored analysis result is invalid") from None
            receipt = CacheReceipt.from_metadata(metadata, body) if command.cache_scope else None
            return WorkResult({"analysis": existing}, cache_hit=receipt.hit if receipt else None)
        if command.cache_scope is not None:
            return self._process_cached(command, key)
        ensure_provider_artifact(
            self.storage,
            key,
            lambda artifact_key: self._read_result(artifact_key, AnalysisResult),
            lambda reserve: self._analyze(command, *self._inputs(command), reserve),
            experiment=self.experiment,
        )
        return WorkResult({"analysis": key})

    def _process_cached(self, command: WorkerCommand, key: str) -> WorkResult:
        assert command.cache_scope is not None and command.transcript_identity is not None
        cache = ArtifactCache(self.storage, Stage.ANALYSIS, command.cache_scope)

        def prepare():
            transcript, roles = self._inputs(command)
            identity = cache.identity(
                {
                    "transcript_identity": command.transcript_identity,
                    "transcript_sha256": fingerprint(transcript.model_dump(mode="json")),
                    "roles": roles.model_dump(mode="json"),
                    "analysis": self.analyzer.cache_settings(),
                    "candidate_schema_version": CANDIDATE_SCHEMA_VERSION,
                    "result_schema_version": RESULT_SCHEMA_VERSION,
                    "validator_version": VALIDATOR_VERSION,
                }
            )

            def validate_cached(body):
                result = self._validate_result(body, AnalysisResult)
                speakers = {turn.id: turn.speaker for turn in transcript.turns}
                evidence = [
                    *(item for topic in result.topics for item in topic.observations),
                    *result.follow_up_questions,
                ]
                expected_status = "supported" if evidence else "insufficient_evidence"
                if (
                    result.provenance != self.provenance
                    or result.evidence_status != expected_status
                    or any(
                        citation_problem(item.supporting_turn_ids, speakers, roles)
                        for item in evidence
                    )
                ):
                    raise InvalidWorkInput("Cached analysis does not match the inputs")
                return result

            return (
                identity,
                validate_cached,
                lambda reserve: self._analyze(command, transcript, roles, reserve),
            )

        _, receipt = ensure_cached_provider_artifact(
            cache,
            key,
            lambda body: self._validate_result(body, AnalysisResult),
            prepare,
            _serialize_result,
            job_id=command.job_id,
            experiment=self.experiment,
        )
        return WorkResult({"analysis": key}, cache_hit=receipt.hit if receipt else None)

    def _inputs(self, command: WorkerCommand) -> tuple[StoredTranscript, SpeakerRoles]:
        transcript_key, roles_key = command.artifacts.transcript, command.artifacts.role_map
        assert transcript_key is not None and roles_key is not None  # Validated analysis command.
        try:
            transcript = StoredTranscript.model_validate(self.storage.get_json(transcript_key))
            roles = SpeakerRoles.model_validate(self.storage.get_json(roles_key))
        except (ArtifactMissing, InvalidArtifact, ValidationError):
            raise InvalidWorkInput("Analysis input is missing or invalid") from None
        if not transcript.contains_roles(roles):
            raise InvalidWorkInput("Confirmed roles do not match the transcript")
        return transcript, roles

    def _analyze(
        self,
        command: WorkerCommand,
        transcript: StoredTranscript,
        roles: SpeakerRoles,
        reserve: Callable[[], None],
    ) -> tuple[AnalysisResult, bytes]:
        reserve()
        with span(
            "provider.analyze",
            attributes={
                "job.id": command.job_id,
                "job.stage": command.stage,
                "job.stage.revision": command.stage_revision,
                "job.provider": "mock" if self.provenance is None else "openrouter",
            },
        ):
            raw = self.analyzer.analyze(transcript, roles)
        try:
            result = validate_analysis(raw, transcript, roles, provenance=self.provenance)
        except ValidationError:
            raise InvalidProviderResponse("Invalid structured analysis response") from None
        return result, _serialize_result(result)

    def _read_result[Result: (AnalysisResult, LegacyAnalysisResult)](
        self,
        key: str,
        contract: type[Result],
    ) -> Result:
        try:
            return self._validate_result(self.storage.get_json(key), contract)
        except InvalidArtifact:
            raise InvalidWorkInput("The stored analysis result is invalid") from None

    @staticmethod
    def _validate_result[Result: (AnalysisResult, LegacyAnalysisResult)](
        body: dict, contract: type[Result]
    ) -> Result:
        try:
            return contract.model_validate(body)
        except ValidationError:
            raise InvalidWorkInput("The stored analysis result is invalid") from None
