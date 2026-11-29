"""Stage-owned resumable operations and the synchronous adapter."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from image_clarus.artifacts import ArtifactError
from image_clarus.providers.openai_compatible import ProviderError


@dataclass(frozen=True)
class Terminal:
    result: Any


@dataclass(frozen=True)
class WorkRequired:
    stage: str
    image: Any
    context: Any


@dataclass(frozen=True)
class Request:
    request_id: tuple
    operation: str
    private_payload: dict
    continuation: Any


@dataclass(frozen=True)
class Publish:
    publication_id: str
    validated_bytes: bytes
    validator: Callable
    continuation: Any


@dataclass(frozen=True)
class ProviderResult:
    request_id: tuple
    content: str | None = None
    error_category: str | None = None


def _provider_outcome(client: Any, step: Request) -> ProviderResult:
    """Run one operation through a resolved adapter; never raises."""
    try:
        content = getattr(client, step.operation)(**step.private_payload["arguments"])
        return ProviderResult(step.request_id, content=content)
    except ProviderError as error:
        return ProviderResult(step.request_id, error_category=error.category)
    except Exception:  # noqa: BLE001 - request-local provider fault
        return ProviderResult(step.request_id, error_category="provider_unavailable")


@dataclass(frozen=True)
class PublicationResult:
    publication_id: str
    error: ArtifactError | None = None


def mark_transform_started(services: Any) -> None:
    callback = getattr(services, "on_transform_started", None)
    if callback is not None:
        if not callable(callback):
            raise TypeError("invalid transformation callback")
        callback()


class StageDriver:
    """Caller-driven stage continuation, suspended at protocol boundaries."""

    _ABSENT = object()

    def __init__(
        self,
        stage,
        work: WorkRequired,
        services,
        *,
        start_or_resume=None,
        on_transform_started=None,
        on_provider_request=None,
        on_provider_result=None,
        resume=None,
    ):
        if not isinstance(work, WorkRequired):
            raise TypeError("invalid stage work")
        self._stage = stage
        self._services = services
        self._advance_stage = (
            stage.start_or_resume if start_or_resume is None else start_or_resume
        )
        self._on_provider_request = on_provider_request
        self._on_provider_result = on_provider_result
        if on_transform_started is None:
            on_transform_started = getattr(services, "on_transform_started", None)
        self._transform_callback = on_transform_started
        self._transform_started = False
        self._request_started = False
        self._consumed = False
        self._current = work if resume is None else resume
        if not isinstance(self._current, (WorkRequired, Request, Publish, Terminal)):
            raise TypeError("invalid stage continuation")

    @property
    def current(self) -> WorkRequired | Request | Publish | Terminal:
        return self._current

    def _invoke_stage(self, context, result):
        services = self._services
        try:
            previous = getattr(services, "on_transform_started", self._ABSENT)
        except AttributeError:
            previous = self._ABSENT

        def notify_transform() -> None:
            if self._transform_started:
                return
            self._transform_started = True
            if self._transform_callback is not None:
                if not callable(self._transform_callback):
                    raise TypeError("invalid transformation callback")
                self._transform_callback()

        try:
            services.on_transform_started = notify_transform
            return self._advance_stage(context, result)
        except BaseException:
            self._consumed = True
            raise
        finally:
            if previous is self._ABSENT:
                try:
                    delattr(services, "on_transform_started")
                except AttributeError:
                    pass
            else:
                services.on_transform_started = previous

    def request_started(self, request: Request) -> None:
        if self._consumed or not isinstance(self._current, Request):
            raise ValueError("no current provider request")
        if request is not self._current:
            raise ValueError("provider request identity mismatch")
        if self._request_started:
            raise ValueError("provider request already started")
        self._request_started = True
        if self._on_provider_request is not None:
            try:
                self._on_provider_request(request)
            except BaseException:
                self._consumed = True
                raise

    def advance(
        self,
        result: ProviderResult | PublicationResult | None = None,
        *,
        defer_transformation: bool = False,
    ) -> WorkRequired | Request | Publish | Terminal:
        if self._consumed or isinstance(self._current, Terminal):
            raise ValueError("stage continuation already consumed")
        current = self._current
        if isinstance(current, WorkRequired):
            if result is not None:
                raise TypeError("work does not accept a result")
            if defer_transformation:
                return current
            following = self._invoke_stage(current.context, None)
        elif isinstance(current, Request):
            if result is None:
                return current
            if not isinstance(result, ProviderResult):
                raise TypeError("invalid provider result")
            if not self._request_started:
                raise ValueError("provider request has not started")
            if result.request_id != current.request_id:
                raise ValueError("provider result identity mismatch")
            if self._on_provider_result is not None:
                try:
                    self._on_provider_result(current, result)
                except BaseException:
                    self._consumed = True
                    raise
            self._request_started = False
            following = self._invoke_stage(current.continuation, result)
        elif isinstance(current, Publish):
            if result is None:
                return current
            if not isinstance(result, PublicationResult):
                raise TypeError("invalid publication result")
            if result.publication_id != current.publication_id:
                raise ValueError("publication result identity mismatch")
            following = self._invoke_stage(current.continuation, result)
        else:
            raise TypeError("invalid stage continuation")

        if not isinstance(following, (WorkRequired, Request, Publish, Terminal)):
            self._consumed = True
            raise TypeError("invalid stage continuation")
        self._current = following
        if isinstance(following, Request):
            self._request_started = False
        return following


def perform_publication(step: Publish, services) -> PublicationResult:
    """Perform the existing artifact write and return its acknowledgement."""
    try:
        services.artifacts.write(
            step.continuation.output,
            step.validated_bytes,
            step.validator,
            validation_category=step.continuation.validation_category,
        )
    except ArtifactError as error:
        return PublicationResult(step.publication_id, error)
    return PublicationResult(step.publication_id)


def drive(
    stage,
    work,
    services,
    *,
    start_or_resume: Callable | None = None,
    call_provider: Callable[[Request], ProviderResult] | None = None,
    on_provider_request: Callable[[Request], None] | None = None,
    on_provider_result: Callable[[Request, ProviderResult], None] | None = None,
    submit_provider: Callable[[Request], Any] | None = None,
    await_provider: Callable[[Any], ProviderResult] | None = None,
    defer_transformation: bool = False,
    resume: Any = None,
):
    """Drive one stage synchronously through the shared continuation driver.

    A complete submit/await pair takes precedence over ``call_provider``;
    partial pairs retain the historical fallback. Transformation deferral
    remains a post-inspection boundary in this adapter.
    """
    driver = StageDriver(
        stage,
        work,
        services,
        start_or_resume=start_or_resume,
        on_provider_request=on_provider_request,
        on_provider_result=on_provider_result,
        resume=resume,
    )
    if resume is None:
        # The synchronous adapter's initial stage inspection/decision is not
        # itself the deferred transformation turn; preserve its historical seam.
        step = driver.advance()
    else:
        step = driver.current

    while not isinstance(step, Terminal):
        if defer_transformation and isinstance(step, WorkRequired):
            return step
        if isinstance(step, Request):
            payload = step.private_payload
            if submit_provider is not None and await_provider is not None:
                # The concurrent adapter reserves ownership in submit_provider.
                # Emit the admitted request fact only after that reservation,
                # then let await_provider launch the transport.
                pending = submit_provider(step)
                driver.request_started(step)
                result = await_provider(pending)
            elif call_provider is not None:
                driver.request_started(step)
                result = call_provider(step)
            else:
                driver.request_started(step)
                client = services.provider_factory(
                    payload["provider"], payload["model"]
                )
                result = _provider_outcome(client, step)
            step = driver.advance(result)
        elif isinstance(step, Publish):
            step = driver.advance(perform_publication(step, services))
        else:
            raise TypeError("invalid stage continuation")
    driver._consumed = True
    return step.result
