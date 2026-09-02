# GrowthBook OpenFeature Provider for Python

[![PyPI version](https://badge.fury.io/py/growthbook-openfeature-provider.svg)](https://badge.fury.io/py/growthbook-openfeature-provider)
[![Build and Test](https://github.com/growthbook/growthbook-openfeature-provider-python/actions/workflows/ci.yml/badge.svg)](https://github.com/growthbook/growthbook-openfeature-provider-python/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A Python implementation of an [OpenFeature](https://openfeature.dev/) provider for [GrowthBook](https://www.growthbook.io/), enabling standardized feature flag evaluation in Python applications.

## Requirements

- Python 3.10 or higher
- OpenFeature SDK 0.10.x
- GrowthBook Python SDK 3.x

## Features

- Full implementation of the OpenFeature provider interface
- Support for all flag types (boolean, string, integer, float, object)
- Proper context mapping between OpenFeature and GrowthBook
- Asynchronous and synchronous initialization options
- OpenFeature tracking (`client.track()`) forwarded to GrowthBook events
- Comprehensive error handling
- Resource cleanup utilities

## Installation

```bash
pip install growthbook-openfeature-provider
```

## Quick Start

### Synchronous Usage

```python
from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from growthbook_openfeature_provider import GrowthBookProvider, GrowthBookProviderOptions

provider = GrowthBookProvider(GrowthBookProviderOptions(
    api_host="https://cdn.growthbook.io",
    client_key="sdk-abc123"  # Replace with your actual SDK key
))

# set_provider_and_wait initializes the provider and blocks until it is READY.
# Plain set_provider() initializes on a background thread, so flags evaluated
# immediately afterwards race it and return PROVIDER_NOT_READY.
api.set_provider_and_wait(provider)

client = api.get_client("my-app")
context = EvaluationContext(
    targeting_key="user-123",
    attributes={"country": "US", "premium": True}
)

value = client.get_boolean_value("my-flag", False, context)
print(f"Flag value: {value}")

# Clean up. OpenFeature also calls this for you via api.shutdown().
provider.shutdown()
```

### Async Usage

Await the boot yourself, then register. Both steps are needed: `initialize_async()`
starts the GrowthBook client and `set_provider_and_wait()` registers it (the
repeat initialize is a no-op).

```python
import asyncio
from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from growthbook_openfeature_provider import GrowthBookProvider, GrowthBookProviderOptions

async def main():
    provider = GrowthBookProvider(GrowthBookProviderOptions(
        api_host="https://cdn.growthbook.io",
        client_key="sdk-abc123"
    ))

    await provider.initialize_async()
    api.set_provider_and_wait(provider)

    context = EvaluationContext(
        targeting_key="user-123",
        attributes={
            "country": "US",
            "email": "user@example.com",
            "premium": True
        }
    )

    # Go through the OpenFeature client, not the provider. The client applies
    # hooks and telemetry; calling provider.resolve_*_details_async directly
    # bypasses both.
    client = api.get_client("my-app")
    details = await client.get_boolean_details_async("my-flag", False, context)
    print(f"Flag value: {details.value}, reason: {details.reason}")

    await provider.close()

asyncio.run(main())
```

## Configuration Options

The `GrowthBookProviderOptions` class accepts the following parameters:

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `api_host` | `str` | URL of the GrowthBook API | Required |
| `client_key` | `str` | API key for authentication | Required |
| `decryption_key` | `str` | Key for encrypted features | `""` |
| `cache_ttl` | `int` | Cache duration in seconds | `60` |
| `enabled` | `bool` | Whether GrowthBook is enabled | `True` |
| `qa_mode` | `bool` | Enable QA mode for testing | `False` |
| `on_experiment_viewed` | `AsyncTrackingCallback` | Callback when experiments are viewed | `None` |
| `sticky_bucket_service` | `AbstractStickyBucketService` | Service for consistent experiment assignments | `None` |
| `event_logger` | `AsyncEventLogger` | Logger used by `track()` to forward events | `None` |
| `tracking_plugins` | `list[PluginLike]` | GrowthBook plugins, e.g. the tracking plugin | `None` |

GrowthBook invokes `on_experiment_viewed` with **keyword arguments**, so your
callback must name its parameters exactly:

```python
def on_experiment_viewed(*, experiment, result, user_context):
    ...
```

## Evaluation Context

The provider maps OpenFeature evaluation context to GrowthBook user context:

- The `targeting_key` is mapped to the `id` attribute
- An explicit `id` attribute takes precedence over `targeting_key`
- All other attributes are passed through directly

GrowthBook buckets on `id` by default, but a missing `id` never blocks
evaluation: plain flags need no subject at all, and experiments may hash on a
custom attribute such as `deviceId`. GrowthBook skips only the rules whose
hash attribute is absent from the context.

Example:

```python
context = EvaluationContext(
    targeting_key="user-123",
    attributes={
        "country": "US",
        "deviceId": "device-456",
        "premium": True
    }
)
```

This creates a GrowthBook context with:

```json
{
  "id": "user-123",
  "country": "US",
  "deviceId": "device-456",
  "premium": true
}
```

## Flag Evaluation

The provider supports all OpenFeature flag types with both synchronous and asynchronous methods:

### Synchronous Methods (for sync contexts)

```python
# Boolean flags
boolean_value = client.get_boolean_value("my-boolean-flag", False, context)

# String flags
string_value = client.get_string_value("my-string-flag", "default", context)

# Integer flags
int_value = client.get_integer_value("my-number-flag", 0, context)

# Float flags
float_value = client.get_float_value("my-float-flag", 0.0, context)

# Object flags
object_value = client.get_object_value("my-object-flag", {"default": True}, context)
```

### Asynchronous Methods (recommended for async contexts)

Use the OpenFeature client's `_async` methods. They dispatch to the provider's
async resolvers while still applying hooks and telemetry — calling
`provider.resolve_*_details_async` directly skips both.

```python
client = api.get_client("my-app")

# Boolean flags
boolean_value = await client.get_boolean_value_async("my-boolean-flag", False, context)
boolean_details = await client.get_boolean_details_async("my-boolean-flag", False, context)

# String flags
string_value = await client.get_string_value_async("my-string-flag", "default", context)

# Integer flags
int_value = await client.get_integer_value_async("my-number-flag", 0, context)

# Float flags
float_value = await client.get_float_value_async("my-float-flag", 0.0, context)

# Object flags
object_value = await client.get_object_value_async("my-object-flag", {"default": True}, context)
```

### Evaluation Results

Evaluation results include `value`, `reason`, `variant` and, on failure,
`error_code`:

```python
details = await client.get_boolean_details_async("my-flag", False, context)
print(f"Value: {details.value}")
print(f"Reason: {details.reason}")        # SPLIT for experiments, TARGETING_MATCH for rules
print(f"Variant: {details.variant}")      # variation id for experiments, rule id otherwise
print(f"Error: {details.error_code}")     # e.g. FLAG_NOT_FOUND for an unknown flag
```

Reasons map from GrowthBook's evaluation source:

| GrowthBook source | OpenFeature reason | Variant |
| --- | --- | --- |
| `experiment` | `SPLIT` | variation id |
| `force` | `TARGETING_MATCH` | rule id |
| `override` | `STATIC` | rule id |
| `prerequisite` (blocked) | `DEFAULT` | — |
| `defaultValue` | `DEFAULT` | rule id, if any |
| `unknownFeature` | `ERROR` (`FLAG_NOT_FOUND`) | — |
| `cyclicPrerequisite` | `ERROR` (`PARSE_ERROR`) | — |

The `force` mapping is lossy by necessity: GrowthBook reports `force` for forced
rules whether or not the rule carried conditions or rollout coverage, and the
result does not include the rule definition. Consumers needing the distinction
can read the raw source and rule id from the evaluation details.

## Tracking

OpenFeature's tracking API forwards to GrowthBook events:

```python
from openfeature.track import TrackingEventDetails

client.track("purchase", context, TrackingEventDetails(value=42, attributes={"sku": "abc-1"}))
```

The numeric `value` is folded into the GrowthBook event properties alongside the
attributes. Inside a running event loop the event is scheduled fire-and-forget,
so the caller is not blocked; from a plain synchronous caller there is no loop
to schedule on, so the event is driven to completion inline — how long that
takes is up to the configured event logger. Either way a failure is logged
rather than raised. Tracking requires an `event_logger` or the GrowthBook
tracking plugin on `GrowthBookProviderOptions` — without one GrowthBook logs a
warning and drops the event.

## Error Handling

The provider handles various error conditions gracefully:

- **Uninitialized provider**: Returns `PROVIDER_NOT_READY` error
- **Unknown flag**: Returns `FLAG_NOT_FOUND`, so a typo is distinguishable from
  a flag that is deliberately off. The value is still your default.
- **Type mismatch**: Returns `TYPE_MISMATCH` error. Flag values are validated,
  not coerced — reading a string flag with `get_boolean_value` is an error
  rather than `bool("false") == True`. The one exception is an integer flag read
  through `get_float_value`, which widens losslessly (GrowthBook, like JSON, has
  a single number type).
- **Network failures**: Returns default values with `ERROR` reason
- **General exceptions**: Returns `GENERAL` error with message

## Resource Cleanup

`api.shutdown()` closes the provider for you. To do it directly:

```python
# Sync
provider.shutdown()

# Async
await provider.close()
```

## Examples

See the [examples](./examples) directory for more usage examples, including:

- Basic usage patterns
- FastAPI integration
- Error handling
- Performance optimization

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add some amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Acknowledgements

- [OpenFeature](https://openfeature.dev/) - For the feature flag standard
- [GrowthBook](https://www.growthbook.io/) - For the feature flagging and experimentation platform
