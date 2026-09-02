from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from dataclasses import dataclass
import asyncio
import logging
import traceback

# OpenFeature imports - based on openfeature-sdk>=0.10.0
from openfeature.provider import AbstractProvider, Metadata
from openfeature.evaluation_context import EvaluationContext
from openfeature.hook import Hook
from openfeature.track import TrackingEventDetails
from openfeature.flag_evaluation import (
    FlagResolutionDetails,
    FlagValueType,
    Reason,
    ErrorCode,
)

from growthbook.growthbook_client import GrowthBookClient
from growthbook.common_types import Options, UserContext
from growthbook import (
    AbstractStickyBucketService,
    AsyncTrackingCallback,
    AsyncEventLogger,
    PluginLike,
)

logger = logging.getLogger(__name__)

# What OpenFeature's object accessors accept, per FeatureProvider. Narrower
# annotations here (e.g. Union[dict, list]) violate Liskov and fail mypy.
ObjectValue = Union[Sequence[FlagValueType], Mapping[str, FlagValueType]]

# GrowthBook FeatureResult.source -> OpenFeature Reason. GrowthBook sets both
# `ruleId` and `experimentResult` on experiment results, so `source` is the only
# field that distinguishes them; branching on `ruleId` first would report every
# experiment as a targeting match.
# The force mapping is lossy by necessity: GrowthBook reports "force" for
# forced rules whether or not the rule carried conditions or rollout coverage,
# and the result does not include the rule definition. Overrides are
# programmatic forces (STATIC), and a prerequisite-blocked feature falls back
# to the caller's default (DEFAULT); both match the JS and Go providers.
_SOURCE_TO_REASON = {
    "experiment": Reason.SPLIT,
    "force": Reason.TARGETING_MATCH,
    "override": Reason.STATIC,
    "prerequisite": Reason.DEFAULT,
    "defaultValue": Reason.DEFAULT,
}

# Sources that mean GrowthBook could not evaluate the flag at all, rather than
# evaluating it to a value. Mirrors the JavaScript provider's translate-result,
# so a missing flag is reported the same way in both SDKs.
_SOURCE_TO_ERROR = {
    "unknownFeature": ErrorCode.FLAG_NOT_FOUND,
    "cyclicPrerequisite": ErrorCode.PARSE_ERROR,
}


@dataclass
class GrowthBookProviderOptions:
    """Configuration options for GrowthBook provider.

    Args:
        api_host: URL of the GrowthBook API
        client_key: API key for authentication
        decryption_key: Optional key for encrypted features
        cache_ttl: Cache duration in seconds (default: 60)
        enabled: Whether GrowthBook is enabled (default: True)
        qa_mode: Enable QA mode for testing (default: False)
        on_experiment_viewed: Optional callback when experiments are viewed.
            GrowthBook invokes it with keyword arguments, so implementations
            must name their parameters ``experiment``, ``result`` and
            ``user_context``.
        sticky_bucket_service: Optional service for consistent experiment assignments
        event_logger: Optional logger used by ``track()`` to forward events
        tracking_plugins: Optional GrowthBook plugins, e.g. the tracking plugin
            required for ``track()`` to reach the GrowthBook ingestor
    """
    api_host: str
    client_key: str
    decryption_key: str = ""
    cache_ttl: int = 60
    enabled: bool = True
    qa_mode: bool = False
    on_experiment_viewed: Optional[AsyncTrackingCallback] = None
    sticky_bucket_service: Optional[AbstractStickyBucketService] = None
    event_logger: Optional[AsyncEventLogger] = None
    tracking_plugins: Optional[List[PluginLike]] = None

_TYPE_MISMATCH = object()


def _check_type(value: Any, expected: Union[type, Tuple[type, ...]]) -> Any:
    """Validate a flag value against the type the caller asked for.

    Returns the value to use, or the ``_TYPE_MISMATCH`` sentinel. Values are
    validated rather than coerced: coercion would turn a mistyped flag into a
    plausible wrong value (``bool("false")`` is ``True``, ``list`` of a dict
    yields its keys).

    Two Python-specific wrinkles are handled here:

    * ``bool`` is a subclass of ``int``, so a plain isinstance check would let
      ``True`` satisfy an integer flag and vice versa. Both are rejected.
    * OpenFeature splits integer and float accessors while GrowthBook (like
      JSON) has a single number type, so an integer is widened to satisfy a
      float flag. That is lossless; the reverse is not, and stays rejected.
    """
    if expected is object:
        return value

    types = expected if isinstance(expected, tuple) else (expected,)
    is_bool_expected = bool in types

    if isinstance(value, bool) != is_bool_expected:
        return _TYPE_MISMATCH

    if float in types and isinstance(value, int) and not isinstance(value, bool):
        return float(value)

    return value if isinstance(value, types) else _TYPE_MISMATCH


def _type_name(expected: Union[type, Tuple[type, ...]]) -> str:
    if isinstance(expected, tuple):
        return " or ".join(t.__name__ for t in expected)
    return expected.__name__


def run_async_legacy(coro):
    """
    Run a coroutine in the current event loop or create a new one if needed.
    Legacy run_async function for backward compatibility.
    
    This function is kept for existing sync contexts that still need it,
    but the preferred approach is to use the native async methods when possible.
    
    In async contexts, this will fail with a clear error message directing
    users to use the native async methods instead.
    """
    # Quick check for running loop first (most common case in async contexts)
    try:
        asyncio.get_running_loop()
        # We're in an async context - run in separate thread
        logger.debug("run_async_legacy called from async context - using ThreadPoolExecutor")
        
        def run_in_thread():
            return asyncio.run(coro)
        
        # Execute in thread pool
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_in_thread)
            return future.result()  # blocks until the result is ready - Fix to support backwards compatibility
    except RuntimeError:
        # Not in async context, proceed with sync handling
        pass

    # Sync context handling
    try:
        loop = asyncio.get_event_loop()
        created_new_loop = False
    except RuntimeError:
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            created_new_loop = True
        except RuntimeError as e:
            raise RuntimeError("No event loop found and unable to create one") from e

    try:
        return loop.run_until_complete(coro)
    except Exception as e:
        raise e
    finally:
        if created_new_loop:
            try:
                loop.close()
            except Exception:
                pass  # Ignore cleanup errors

class GrowthBookProvider(AbstractProvider):
    """GrowthBook provider implementation for OpenFeature.
    
    This provider integrates GrowthBook feature flags with the OpenFeature SDK.

    Note: While OpenFeature supports optional evaluation context,
    GrowthBook requires user context for proper targeting. It's recommended
    to always provide evaluation context with targeting information.
    
    Example usage:
    ```python
    from openfeature import api
    from growthbook_openfeature_provider import GrowthBookProvider, GrowthBookProviderOptions

    provider = GrowthBookProvider(GrowthBookProviderOptions(
        api_host="https://cdn.growthbook.io",
        client_key="sdk-abc123"
    ))

    # set_provider_and_wait blocks until the provider is READY. Plain
    # set_provider() initializes on a background thread, so evaluations made
    # immediately afterwards race it and return PROVIDER_NOT_READY.
    api.set_provider_and_wait(provider)

    client = api.get_client()
    value = client.get_boolean_value("my-flag", False)
    ```

    In an async application, await the boot first and then register. Both calls
    are needed: initialize_async() boots the client, set_provider registers it
    (and is a no-op re-initialize).

    ```python
    await provider.initialize_async()
    api.set_provider_and_wait(provider)
    ```
    """
    
    def __init__(self, provider_options: GrowthBookProviderOptions):
        """Initialize GrowthBook provider with configuration options"""
        self.gb_options = Options(
            api_host=provider_options.api_host,
            client_key=provider_options.client_key,
            decryption_key=provider_options.decryption_key,
            cache_ttl=provider_options.cache_ttl,
            enabled=provider_options.enabled,
            qa_mode=provider_options.qa_mode,
            sticky_bucket_service=provider_options.sticky_bucket_service,
            on_experiment_viewed=provider_options.on_experiment_viewed,
            event_logger=provider_options.event_logger,
            tracking_plugins=provider_options.tracking_plugins,
        )

        self.client: Optional[GrowthBookClient] = None
        self.initialized = False
        self._closed = False
        self._tracking_tasks: set = set()
        self._lifecycle_tasks: set = set()

    def initialize(self, evaluation_context: Optional[EvaluationContext] = None) -> None:
        """Initialize the GrowthBook client.

        This is the OpenFeature lifecycle hook: the SDK calls it with the global
        evaluation context when the provider is registered via ``set_provider``.
        It is synchronous by contract, so the async client boot is driven to
        completion here.

        The ``evaluation_context`` argument is accepted for contract conformance
        but deliberately not stored: unlike the JavaScript SDK, which keeps a
        separate ``globalAttributes`` bag on the client, the OpenFeature Python
        SDK merges global, transaction, client and invocation context before
        every ``resolve_*`` call. Retaining it here would apply it twice.
        """
        run_async_legacy(self._initialize())

    async def initialize_async(self, evaluation_context: Optional[EvaluationContext] = None) -> None:
        """Initialize the GrowthBook client from an async application.

        Use this instead of ``initialize()`` when you are already inside an event
        loop and want to await the boot directly. Registering the provider with
        ``set_provider()`` afterwards is still required.
        """
        await self._initialize()

    async def _initialize(self) -> None:
        # Idempotent: an async application awaits initialize_async() and then
        # registers the provider, at which point OpenFeature calls initialize()
        # again. Re-booting here would strand the first client and its
        # background refresh.
        if self.client is not None:
            return

        # A fresh initialize supersedes any earlier shutdown: re-registering a
        # previously shut-down provider is legitimate.
        self._closed = False

        client = GrowthBookClient(options=self.gb_options)
        loaded = await client.initialize()

        # Shutdown may have run while the boot was awaiting, before self.client
        # was assigned. Completing the assignment would resurrect a provider
        # that believes it is closed, and leak the freshly created client.
        if self._closed:
            await client.close()
            return

        self.client = client

        # `initialized` tracks whether the provider booted, not whether the
        # first feature fetch succeeded. Tying it to the fetch meant a transient
        # network failure at startup pinned the provider to PROVIDER_NOT_READY
        # forever, even after a background refresh recovered the payload.
        self.initialized = True
        if not loaded:
            logger.warning(
                "GrowthBook could not load features during initialization. "
                "Evaluations will return their default values until a background "
                "refresh succeeds."
            )

    def initialize_sync(self):
        """Deprecated alias for :meth:`initialize`."""
        self.initialize()
        return self.initialized

    def shutdown(self) -> None:
        """Close the GrowthBook client.

        This is the OpenFeature lifecycle hook, called when the provider is
        replaced or when ``api.shutdown()`` runs. Without it the client's
        background feature refresh would outlive the provider.

        The client's resources belong to the event loop that created them, so
        when this is called from inside a running loop the close is scheduled
        on that loop rather than driven from a helper thread -- closing
        loop-bound resources cross-thread is what produced
        ``RuntimeError: This event loop is already running`` for async
        applications. Async applications that need the close to complete
        deterministically should ``await provider.close()`` themselves.
        """
        self._closed = True
        if not self.client:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            run_async_legacy(self.close())
            return

        # Not _tracking_tasks: close() drains that set, so parking the close
        # task there would make it await itself and never finish.
        task = loop.create_task(self.close())
        self._lifecycle_tasks.add(task)
        task.add_done_callback(self._lifecycle_tasks.discard)

    def get_metadata(self) -> Metadata:
        """Return provider metadata"""
        return Metadata(name="GrowthBook Provider")

    def get_provider_hooks(self) -> List[Hook]:
        """Return provider-specific hooks"""
        return []

    def _create_user_context(self, evaluation_context: Optional[EvaluationContext] = None) -> UserContext:
        """Convert OpenFeature evaluation context to GrowthBook user context.
        
        Args:
            evaluation_context: OpenFeature evaluation context containing targeting information
            
        Returns:
            GrowthBook user context
        """
        if not evaluation_context:
            return UserContext()

        attributes = {}
        if evaluation_context.attributes:
            attributes = dict(evaluation_context.attributes)

        # GrowthBook buckets on `id`. Map the OpenFeature targeting key onto it,
        # but let an explicitly supplied `id` win: callers who set both (the
        # portable pattern, since the JS and Go providers only read `id`) should
        # get the attribute they named, not have it silently replaced.
        if evaluation_context.targeting_key and not attributes.get('id'):
            attributes['id'] = evaluation_context.targeting_key

        return UserContext(attributes=attributes)

    def _eval_feature_sync(self, flag_key: str, user_context: UserContext):
        """Synchronous version of eval_feature that uses the cached features"""
        if not self.client:
            return None

        return self.client.eval_feature(flag_key, user_context)

    async def _process_flag_evaluation_async(
        self,
        flag_key: str,
        default_value: Any,
        evaluation_context: Optional[EvaluationContext] = None,
        expected_type: Union[type, Tuple[type, ...]] = object,
    ) -> FlagResolutionDetails:
        """Async version of _process_flag_evaluation for use in async contexts."""
        logger.debug(f"Processing flag evaluation for {flag_key} with context {evaluation_context}")

        if not self.client or not self.initialized:
            return FlagResolutionDetails(
                value=default_value,
                error_code=ErrorCode.PROVIDER_NOT_READY,
                reason=Reason.ERROR
            )

        try:
            # Convert OpenFeature context to GrowthBook context
            user_context = self._create_user_context(evaluation_context)

            # No id-required gate here: plain flags need no subject at all, and
            # experiments may hash on a custom attribute such as deviceId.
            # GrowthBook itself skips only the rules whose hash attribute is
            # absent, which is the correct scoping.

            # Evaluate the feature using eval_feature - properly await the async call
            logger.debug(f"Evaluating feature {flag_key} with context {user_context}")
            feature_result = await self.client.eval_feature(flag_key, user_context)

            # Handle feature not found
            if feature_result is None:
                return FlagResolutionDetails(
                    value=default_value,
                    reason=Reason.DEFAULT,
                    error_code=None  # Ensure no error code is set for default values
                )

            # GrowthBook reports an unknown flag or a broken prerequisite chain
            # through `source` with a null value. Check this before the null-value
            # shortcut below, otherwise a missing flag is indistinguishable from a
            # flag that is simply off.
            source: Optional[str] = getattr(feature_result, 'source', None)
            if source in _SOURCE_TO_ERROR:
                return FlagResolutionDetails(
                    value=default_value,
                    error_code=_SOURCE_TO_ERROR[source],
                    error_message=f"GrowthBook could not evaluate '{flag_key}': {source}",
                    reason=Reason.ERROR,
                )

            if feature_result.value is None:
                return FlagResolutionDetails(value=default_value, reason=Reason.DEFAULT)

            value = _check_type(feature_result.value, expected_type)
            if value is _TYPE_MISMATCH:
                return FlagResolutionDetails(
                    value=default_value,
                    error_code=ErrorCode.TYPE_MISMATCH,
                    error_message=(
                        f"Flag '{flag_key}' returned {type(feature_result.value).__name__}, "
                        f"expected {_type_name(expected_type)}"
                    ),
                    reason=Reason.ERROR
                )

            reason = (
                _SOURCE_TO_REASON.get(source, Reason.UNKNOWN)
                if source
                else Reason.DEFAULT
            )

            experiment_result = getattr(feature_result, 'experimentResult', None)
            variant: Optional[str]
            if reason is Reason.SPLIT and experiment_result is not None:
                variant = str(experiment_result.variationId)
            else:
                variant = getattr(feature_result, 'ruleId', None)

            return FlagResolutionDetails(
                value=value,
                variant=variant,
                reason=reason
            )
        except Exception as e:
            logger.error(f"Error during flag evaluation: {e}")
            logger.error(f"Full traceback:\n{traceback.format_exc()}")
            return FlagResolutionDetails(
                value=default_value,
                error_code=ErrorCode.GENERAL,
                error_message=str(e),
                reason=Reason.ERROR
            )

    def _process_flag_evaluation(
        self,
        flag_key: str,
        default_value: Any,
        evaluation_context: Optional[EvaluationContext] = None,
        expected_type: Union[type, Tuple[type, ...]] = object,
    ) -> FlagResolutionDetails:
        """Synchronous version of flag evaluation for OpenFeature interface."""
        return run_async_legacy(self._process_flag_evaluation_async(
            flag_key=flag_key,
            default_value=default_value,
            evaluation_context=evaluation_context,
            expected_type=expected_type
        ))

    def resolve_boolean_details(
        self,
        flag_key: str,
        default_value: bool,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[bool]:
        """Synchronous boolean flag evaluation"""
        return self._process_flag_evaluation(flag_key, default_value, evaluation_context, bool)

    async def resolve_boolean_details_async(
        self,
        flag_key: str,
        default_value: bool,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[bool]:
        """Asynchronous boolean flag evaluation"""
        return await self._process_flag_evaluation_async(flag_key, default_value, evaluation_context, bool)

    def resolve_string_details(
        self,
        flag_key: str,
        default_value: str,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[str]:
        """Synchronous string flag evaluation"""
        return self._process_flag_evaluation(flag_key, default_value, evaluation_context, str)

    async def resolve_string_details_async(
        self,
        flag_key: str,
        default_value: str,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[str]:
        """Asynchronous string flag evaluation"""
        return await self._process_flag_evaluation_async(flag_key, default_value, evaluation_context, str)

    def resolve_integer_details(
        self,
        flag_key: str,
        default_value: int,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[int]:
        """Synchronous integer flag evaluation"""
        return self._process_flag_evaluation(flag_key, default_value, evaluation_context, int)

    async def resolve_integer_details_async(
        self,
        flag_key: str,
        default_value: int,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[int]:
        """Asynchronous integer flag evaluation"""
        return await self._process_flag_evaluation_async(flag_key, default_value, evaluation_context, int)

    def resolve_float_details(
        self,
        flag_key: str,
        default_value: float,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[float]:
        """Synchronous float flag evaluation"""
        return self._process_flag_evaluation(flag_key, default_value, evaluation_context, float)

    async def resolve_float_details_async(
        self,
        flag_key: str,
        default_value: float,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[float]:
        """Asynchronous float flag evaluation"""
        return await self._process_flag_evaluation_async(flag_key, default_value, evaluation_context, float)

    def resolve_object_details(
        self,
        flag_key: str,
        default_value: ObjectValue,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[ObjectValue]:
        """Synchronous object flag evaluation"""
        return self._process_flag_evaluation(flag_key, default_value, evaluation_context, (dict, list))

    async def resolve_object_details_async(
        self,
        flag_key: str,
        default_value: ObjectValue,
        evaluation_context: Optional[EvaluationContext] = None,
    ) -> FlagResolutionDetails[ObjectValue]:
        """Asynchronous object flag evaluation"""
        return await self._process_flag_evaluation_async(flag_key, default_value, evaluation_context, (dict, list))

    async def close(self):
        """Close the provider and cleanup resources"""
        # Let in-flight tracking events finish before tearing the client down,
        # otherwise shutdown silently discards them.
        if self._tracking_tasks:
            await asyncio.gather(*tuple(self._tracking_tasks), return_exceptions=True)

        if self.client:
            await self.client.close()
            self.client = None
            self.initialized = False

    def track(
        self,
        tracking_event_name: str,
        evaluation_context: Optional[EvaluationContext] = None,
        tracking_event_details: Optional[TrackingEventDetails] = None,
    ) -> None:
        """Forward an OpenFeature tracking event to GrowthBook.

        OpenFeature's ``track`` is synchronous while GrowthBook's ``log_event``
        is a coroutine, so the two are bridged differently depending on the
        caller:

        * inside a running event loop the event is scheduled fire-and-forget,
          so the caller is not blocked;
        * from a plain synchronous caller there is no loop to schedule on, so
          the event is driven to completion inline. How long that takes is up
          to the configured event logger.

        Either way a failure is logged rather than raised: tracking must not
        break the calling path.

        Requires an ``event_logger`` or the GrowthBook tracking plugin to be
        configured on :class:`GrowthBookProviderOptions`; without one GrowthBook
        logs a warning and drops the event.
        """
        if not self.client or not self.initialized:
            logger.warning("track() called before the provider was initialized; dropping event")
            return

        user_context = self._create_user_context(evaluation_context)

        # TrackingEventDetails carries a distinguished numeric `value` alongside
        # free-form attributes; GrowthBook takes a single properties dict, so the
        # value is folded in under a "value" key when present.
        properties: Dict[str, Any] = {}
        if tracking_event_details is not None:
            properties.update(tracking_event_details.attributes)
            if tracking_event_details.value is not None:
                properties["value"] = tracking_event_details.value

        coro = self.client.log_event(tracking_event_name, properties, user_context)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            run_async_legacy(coro)
            return

        task = loop.create_task(coro)
        # Retain a reference so the task is not garbage-collected mid-flight, and
        # surface failures instead of letting them vanish into a dropped task.
        self._tracking_tasks.add(task)
        task.add_done_callback(self._tracking_tasks.discard)
        task.add_done_callback(_log_tracking_failure)


def _log_tracking_failure(task: "asyncio.Task[None]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Error forwarding tracking event to GrowthBook: %s", exc)