"""Regression tests for the OpenFeature contract and GrowthBook parity.

These cover the behaviours that were previously wrong or unreachable:

* the provider lifecycle (``initialize`` / ``shutdown``) as OpenFeature calls it
* ``reason`` derived from GrowthBook's ``source`` rather than from ``ruleId``
* type validation instead of silent coercion
* targeting-key handling, including precedence against an explicit ``id``
* ``track()`` forwarding to GrowthBook's event logger

Feature payloads are mocked at the repository boundary so the real GrowthBook
evaluation logic runs; asserting against hand-built ``FeatureResult`` mocks
would not exercise the mapping under test.
"""
import pytest
from unittest.mock import patch, AsyncMock

from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.flag_evaluation import Reason, ErrorCode
from openfeature.provider import ProviderStatus
from openfeature.track import TrackingEventDetails

from growthbook_openfeature_provider import GrowthBookProvider, GrowthBookProviderOptions
from growthbook_openfeature_provider.provider import run_async_legacy


PAYLOAD = {
    "features": {
        # No rules: served straight from the default.
        "plain-bool": {"defaultValue": True, "rules": []},
        "plain-string": {"defaultValue": "hello", "rules": []},
        "plain-int": {"defaultValue": 42, "rules": []},
        "plain-object": {"defaultValue": {"key": "value"}, "rules": []},
        # A forced rule carrying an id -> TARGETING_MATCH, variant is the rule id.
        "forced": {
            "defaultValue": False,
            "rules": [{"id": "rule-42", "condition": {"country": "US"}, "force": True}],
        },
        # An experiment hashing on a custom attribute: must work without any id.
        "device-experiment": {
            "defaultValue": "control",
            "rules": [
                {
                    "id": "device-rule",
                    "key": "device-experiment",
                    "variations": ["control", "treatment"],
                    "coverage": 1.0,
                    "weights": [0.5, 0.5],
                    "hashAttribute": "deviceId",
                }
            ],
        },
        # A 100%-coverage experiment -> SPLIT, variant is the variation index.
        # GrowthBook sets ruleId here too, which is why `source` has to drive the
        # reason: keying off ruleId reported every experiment as a targeting match.
        "experimented": {
            "defaultValue": "control",
            "rules": [
                {
                    "id": "exp-rule",
                    "key": "my-experiment",
                    "variations": ["control", "treatment"],
                    "coverage": 1.0,
                    "weights": [0.5, 0.5],
                }
            ],
        },
    },
    "savedGroups": {},
}


@pytest.fixture
def provider():
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
        mock_load.return_value = PAYLOAD
        p.initialize()
        yield p
    if p.client:
        run_async_legacy(p.close())


@pytest.fixture
def ctx():
    return EvaluationContext(targeting_key="user-123", attributes={"country": "US"})


# --- lifecycle -------------------------------------------------------------


def test_initialize_matches_openfeature_signature():
    """OpenFeature calls initialize(evaluation_context); it must not be async."""
    import inspect

    sig = inspect.signature(GrowthBookProvider.initialize)
    assert "evaluation_context" in sig.parameters
    assert not inspect.iscoroutinefunction(GrowthBookProvider.initialize)


def test_set_provider_reaches_ready_state():
    """Registering the provider must reach READY, not a swallowed PROVIDER_ERROR.

    Previously initialize() took no evaluation_context, so the registry's call
    raised TypeError, was caught, and the provider sat in ERROR forever.
    """
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    try:
        with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
            mock_load.return_value = PAYLOAD
            api.set_provider_and_wait(p)
            assert api.get_client().get_provider_status() == ProviderStatus.READY
    finally:
        api.clear_providers()


def test_shutdown_closes_the_client():
    """OpenFeature calls shutdown(); without it the client leaked background refresh."""
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
        mock_load.return_value = PAYLOAD
        p.initialize()

    assert p.client is not None
    p.shutdown()
    assert p.client is None
    assert p.initialized is False


def test_failed_feature_load_does_not_pin_provider_to_not_ready():
    """A transient fetch failure must not brick the provider permanently.

    `initialized` used to be assigned the result of the first feature fetch, so
    a startup blip meant every later evaluation returned PROVIDER_NOT_READY even
    once a background refresh had recovered the payload.
    """
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    try:
        with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
            mock_load.side_effect = RuntimeError("network down")
            p.initialize()

        assert p.initialized is True
        result = p.resolve_boolean_details(
            "plain-bool", False, EvaluationContext(targeting_key="user-123")
        )
        # No features loaded, so the default is served -- but as DEFAULT, not as
        # a permanent PROVIDER_NOT_READY error.
        assert result.error_code != ErrorCode.PROVIDER_NOT_READY
    finally:
        if p.client:
            run_async_legacy(p.close())


def test_initialize_is_idempotent():
    """An async app inits itself and then registers; the second call must no-op."""
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    try:
        with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
            mock_load.return_value = PAYLOAD
            p.initialize()
            first_client = p.client
            p.initialize()
            assert p.client is first_client
    finally:
        if p.client:
            run_async_legacy(p.close())


# --- reason mapping --------------------------------------------------------


def test_default_value_reports_default(provider, ctx):
    result = provider.resolve_boolean_details("plain-bool", False, ctx)
    assert result.value is True
    assert result.reason == Reason.DEFAULT


def test_forced_rule_reports_targeting_match(provider, ctx):
    result = provider.resolve_boolean_details("forced", False, ctx)
    assert result.value is True
    assert result.reason == Reason.TARGETING_MATCH
    assert result.variant == "rule-42"


def test_experiment_reports_split_not_targeting_match(provider, ctx):
    """GrowthBook sets ruleId on experiment results too.

    The old code checked ruleId first, so this case reported TARGETING_MATCH
    with the rule id and the experiment branch was unreachable.
    """
    result = provider.resolve_string_details("experimented", "fallback", ctx)
    assert result.reason == Reason.SPLIT
    assert result.value in ("control", "treatment")
    assert result.variant in ("0", "1")


def test_unknown_flag_reports_flag_not_found(provider, ctx):
    """A missing flag must be distinguishable from a flag that is simply off.

    GrowthBook signals this via source="unknownFeature" with a null value, which
    the null-value shortcut used to swallow into a plain DEFAULT. The JavaScript
    provider reports FLAG_NOT_FOUND here, so Python now matches.
    """
    result = provider.resolve_boolean_details("no-such-flag", False, ctx)
    assert result.value is False
    assert result.error_code == ErrorCode.FLAG_NOT_FOUND
    assert result.reason == Reason.ERROR


# --- type validation -------------------------------------------------------


@pytest.mark.parametrize(
    "flag_key,resolver,default",
    [
        ("plain-string", "resolve_boolean_details", False),
        ("plain-int", "resolve_string_details", "fallback"),
        ("plain-bool", "resolve_integer_details", 0),
        ("plain-object", "resolve_string_details", "fallback"),
        ("plain-bool", "resolve_object_details", {}),
    ],
)
def test_type_mismatch_returns_default_and_error(provider, ctx, flag_key, resolver, default):
    """Mistyped flags must surface TYPE_MISMATCH rather than coerce.

    Coercion previously produced plausible wrong values: bool("false") is True,
    str(123) is "123", list of a dict yields its keys.
    """
    result = getattr(provider, resolver)(flag_key, default, ctx)
    assert result.value == default
    assert result.error_code == ErrorCode.TYPE_MISMATCH
    assert result.reason == Reason.ERROR


def test_bool_is_not_accepted_as_integer(provider, ctx):
    """bool subclasses int in Python; an isinstance check alone would let it pass."""
    result = provider.resolve_integer_details("plain-bool", 7, ctx)
    assert result.value == 7
    assert result.error_code == ErrorCode.TYPE_MISMATCH


def test_integer_widens_to_float(provider, ctx):
    """GrowthBook has one number type while OpenFeature splits int/float.

    Widening is lossless, so an int flag satisfies a float accessor and is
    returned as a float.
    """
    result = provider.resolve_float_details("plain-int", 0.0, ctx)
    assert result.error_code is None
    assert result.value == 42.0
    assert isinstance(result.value, float)


def test_float_does_not_narrow_to_integer(provider, ctx):
    """The reverse conversion loses precision and must be rejected."""
    with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
        mock_load.return_value = {
            "features": {"floaty": {"defaultValue": 3.9, "rules": []}},
            "savedGroups": {},
        }
        p = GrowthBookProvider(
            GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
        )
        p.initialize()

    try:
        result = p.resolve_integer_details("floaty", 0, ctx)
        assert result.value == 0
        assert result.error_code == ErrorCode.TYPE_MISMATCH
    finally:
        run_async_legacy(p.close())


# --- targeting key ---------------------------------------------------------


def test_targeting_key_populates_growthbook_id(provider):
    context = EvaluationContext(targeting_key="user-123", attributes={"country": "US"})
    user_context = provider._create_user_context(context)
    assert user_context.attributes["id"] == "user-123"


def test_explicit_id_wins_over_targeting_key(provider):
    """Setting both is the portable pattern; the named attribute must not be clobbered."""
    context = EvaluationContext(
        targeting_key="from-targeting-key", attributes={"id": "explicit-id"}
    )
    user_context = provider._create_user_context(context)
    assert user_context.attributes["id"] == "explicit-id"


def test_no_targeting_key_still_evaluates_plain_flags(provider):
    """A missing id must not block evaluation.

    Plain flags need no subject at all, and experiments may hash on custom
    attributes. A blanket TARGETING_KEY_MISSING error here broke both; only
    the rules whose hash attribute is absent should be skipped, and GrowthBook
    already does that scoping itself.
    """
    result = provider.resolve_boolean_details("plain-bool", False, EvaluationContext())
    assert result.value is True
    assert result.error_code is None
    assert result.reason == Reason.DEFAULT


def test_experiment_on_custom_hash_attribute_works_without_id(provider):
    """An experiment hashing on deviceId must assign with no id present."""
    context = EvaluationContext(attributes={"deviceId": "device-42"})
    result = provider.resolve_string_details("device-experiment", "fallback", context)
    assert result.reason == Reason.SPLIT
    assert result.value in ("control", "treatment")


# --- tracking --------------------------------------------------------------


def test_track_forwards_to_log_event(provider, ctx):
    """TrackingEventDetails splits value from attributes; GrowthBook takes one dict."""
    provider.client.log_event = AsyncMock()
    details = TrackingEventDetails(value=42, attributes={"sku": "abc-1"})
    provider.track("purchase", ctx, details)

    provider.client.log_event.assert_awaited_once()
    event_name, properties, user_context = provider.client.log_event.await_args.args
    assert event_name == "purchase"
    assert properties == {"sku": "abc-1", "value": 42}
    assert user_context.attributes["id"] == "user-123"


def test_track_without_details_sends_empty_properties(provider, ctx):
    provider.client.log_event = AsyncMock()
    provider.track("pageview", ctx)

    _, properties, _ = provider.client.log_event.await_args.args
    assert properties == {}


async def test_close_waits_for_inflight_tracking_events():
    """Shutdown must not silently discard events already scheduled."""
    import asyncio

    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
        mock_load.return_value = PAYLOAD
        await p.initialize_async()

    delivered = []

    async def slow_log_event(name, properties, user_context):
        await asyncio.sleep(0.05)
        delivered.append(name)

    p.client.log_event = slow_log_event
    p.track("purchase", EvaluationContext(targeting_key="user-123"))
    assert delivered == []  # scheduled, not yet run

    await p.close()
    assert delivered == ["purchase"]


def test_track_before_initialize_is_a_noop():
    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    p.track("purchase", EvaluationContext(targeting_key="user-123"), {})


def test_tracking_callback_accepts_growthbook_keyword_arguments():
    """GrowthBook invokes on_experiment_viewed with keyword arguments.

    The option was previously typed as a one-positional-argument callable, so
    following the annotation produced a TypeError at assignment time.
    """
    received = {}

    def on_experiment_viewed(*, experiment, result, user_context):
        received["experiment"] = experiment

    options = GrowthBookProviderOptions(
        api_host="https://cdn.growthbook.io",
        client_key="test-key",
        on_experiment_viewed=on_experiment_viewed,
    )
    p = GrowthBookProvider(options)
    assert p.gb_options.on_experiment_viewed is on_experiment_viewed

    p.gb_options.on_experiment_viewed(
        experiment="exp", result="res", user_context="ctx"
    )
    assert received["experiment"] == "exp"


# --- shutdown from async contexts -------------------------------------------


async def test_shutdown_inside_running_loop_schedules_close():
    """shutdown() from async code must not thread-hop the client's teardown.

    The client's resources belong to the caller's loop; closing them from a
    helper thread's fresh loop raised RuntimeError for async applications and
    left the client open. Inside a running loop the close is now scheduled on
    that loop instead.
    """
    import asyncio

    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )
    with patch("growthbook.FeatureRepository.load_features_async") as mock_load:
        mock_load.return_value = PAYLOAD
        await p.initialize_async()

    closed = asyncio.Event()
    original_close = p.client.close

    async def tracking_close():
        await original_close()
        closed.set()

    p.client.close = tracking_close
    p.shutdown()  # called from inside this running loop

    await asyncio.wait_for(closed.wait(), timeout=2)
    assert p.client is None


async def test_shutdown_during_initialize_does_not_resurrect_client():
    """A shutdown that lands mid-boot must win over the completing initialize."""
    import asyncio

    p = GrowthBookProvider(
        GrowthBookProviderOptions(api_host="https://cdn.growthbook.io", client_key="test-key")
    )

    release = asyncio.Event()

    async def slow_load(*args, **kwargs):
        await release.wait()
        return PAYLOAD

    with patch("growthbook.FeatureRepository.load_features_async", side_effect=slow_load):
        boot = asyncio.create_task(p.initialize_async())
        await asyncio.sleep(0.01)  # let the boot reach the awaited load
        p.shutdown()  # arrives before self.client is assigned
        release.set()
        await boot

    assert p.client is None, "initialize completed after shutdown and resurrected the client"
