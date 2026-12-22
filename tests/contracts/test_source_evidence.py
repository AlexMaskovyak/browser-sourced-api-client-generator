"""Check exchange counts and HAR references through discovery and manifest merge."""

from website_client.discovery import Discovery
from website_client.discovery_manifest import merge_manifests
from website_client.discovery_manifest.records import Kind, Manifest
from website_client.manifest_capture import capture_manifest


def test_reordered_copies_keep_both_sources_for_each_distinct_capture_time() -> None:
    """Two reads at different times count twice across reordered copies and retain both HAR IDs."""
    origin = "https://api.example.test"
    first = _capture("first.har", origin, (1, 2))
    copy = _capture("copy.har", origin, (2, 1))
    expected_sources = {artifact.id for manifest in (first, copy) for artifact in manifest.artifacts if artifact.kind is Kind.HAR}
    assert len(expected_sources) == 2, "The fixture must supply two distinct HAR artifacts"

    merged = merge_manifests((first, copy))

    (service,) = merged.services
    assert service.observation_count == 2, "A reordered copy must not double the two timed reads"
    assert service.exchanges is not None, "The merged service must expose its observed exchanges"
    assert len({exchange.id for exchange in service.exchanges}) == 2, "Different capture times need distinct IDs"
    for exchange in service.exchanges:
        assert set(exchange.source_artifacts) == expected_sources, f"Missing HAR evidence for {exchange.id}"


def test_matching_reads_at_different_origins_keep_separate_sources() -> None:
    """Identical paths and times on two hosts produce distinct IDs with only their own HAR references."""
    origins = ("https://east.example.test", "https://west.example.test")
    captures = tuple(_capture(f"source-{index}.har", origin, (1,)) for index, origin in enumerate(origins))
    expected_sources = {
        origin: {artifact.id for artifact in manifest.artifacts if artifact.kind is Kind.HAR} for origin, manifest in zip(origins, captures, strict=True)
    }

    merged = merge_manifests(captures)

    observed_sources = {}
    exchange_ids = set()
    for service in merged.services:
        assert service.observation_count == 1, f"Expected one read at {service.endpoint}"
        assert service.exchanges is not None, f"Missing evidence at {service.endpoint}"
        (exchange,) = service.exchanges
        exchange_ids.add(exchange.id)
        observed_sources[service.endpoint.rstrip("/")] = set(exchange.source_artifacts)
    assert observed_sources == expected_sources, "Each origin must reference only its own HAR"
    assert len(exchange_ids) == 2, "Exchange IDs must distinguish origins"


def _capture(filename: str, origin: str, seconds: tuple[int, ...]) -> Manifest:
    """Return a manifest of synthetic reads from one named HAR.

    Args:
        filename: Exported HAR name.
        origin: Service origin for every request.
        seconds: Capture seconds within the same minute in HAR entry order.
    """
    discovery = Discovery()
    for second in seconds:
        discovery.add(
            {
                "startedDateTime": f"2026-01-01T12:00:{second:02d}Z",
                "request": {"method": "GET", "url": f"{origin}/messages"},
                "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"count": 1}'}},
            }
        )
    files = discovery.files("har")
    files[filename] = files.pop("capture.har")
    return capture_manifest(discovery, files)


def test_shared_origin_keeps_graphql_and_rest_observations_separate() -> None:
    """A REST read and a GraphQL request sharing a host each count only their own exchange."""
    discovery = Discovery()
    discovery.add({"request": {"method": "GET", "url": "https://example.test/orders"}, "response": {"status": 200}})
    discovery.add(
        {
            "request": {
                "method": "POST",
                "url": "https://example.test/graphql",
                "postData": {"text": '{"query":"query Orders { orders { id } }"}'},
            },
            "response": {"status": 200},
        }
    )

    manifest = capture_manifest(discovery, discovery.files("har"))

    by_protocol = {service.protocol.value: service.observation_count for service in manifest.services}
    assert by_protocol == {"openapi": 1, "graphql": 1}, "Protocol boundaries must keep each exchange on its own service"
    assert len({item.id for service in manifest.services for item in service.exchanges or ()}) == 2, "Both IDs must survive"


def test_reversing_merge_preserves_sorted_exchange_inventory() -> None:
    """Overlapping HAR sets preserve independent reads and shared sources in either merge order."""
    first = _capture("first.har", "https://example.test", (1, 2))
    second = _capture("second.har", "https://example.test", (2, 3))

    forward = merge_manifests((first, second)).services[0]
    reverse = merge_manifests((second, first)).services[0]

    assert forward.observation_count == 3, "One shared observation must count only once"
    assert forward.exchanges == reverse.exchanges, "Producer order must not affect the inventory"
    assert sorted(len(item.source_artifacts) for item in forward.exchanges or ()) == [1, 1, 2], "Only the overlapping read has two sources"
