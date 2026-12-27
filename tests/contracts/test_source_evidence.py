"""Check exchange counts and HAR references through discovery and manifest merge."""

from website_client.discovery import Discovery
from website_client.discovery_manifest import merge_manifests
from website_client.discovery_manifest.records import Kind, Manifest
from website_client.manifest_capture import capture_manifest


def test_reordered_copies_keep_both_sources_for_each_distinct_capture_time() -> None:
    """Two reads at different times count twice across reordered copies and retain both HAR IDs."""
    origin = "https://api.example.test"
    original = _capture_reads("first.har", origin, (1, 2))
    reordered = _capture_reads("copy.har", origin, (2, 1))
    original_ids = _har_ids(original)
    reordered_ids = _har_ids(reordered)
    expected_sources = original_ids | reordered_ids

    merged = merge_manifests((original, reordered))

    # Both copies must remain traceable even though they contain the same reads.
    source_count = len(expected_sources)
    assert source_count == 2, f"Expected two distinct HAR files, got {expected_sources}"
    (service,) = merged.services
    assert service.observation_count == 2, f"Expected two timed reads across both files, got {service.observation_count}"
    assert service.exchanges is not None, "The merged service must expose its observed exchanges"
    exchange_ids = {exchange.id for exchange in service.exchanges}
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected distinct IDs for both capture times, got {exchange_ids}"
    for exchange in service.exchanges:
        observed_sources = set(exchange.source_artifacts)
        assert observed_sources == expected_sources, f"Expected both HAR files for {exchange.id}, got {observed_sources}"


def _capture_reads(filename: str, origin: str, seconds: tuple[int, ...]) -> Manifest:
    """Return a manifest with one synthetic message read per supplied capture time.

    Args:
        filename: Name of the sanitized HAR file in the manifest.
        origin: HTTPS server that handles every read.
        seconds: Seconds within the same minute, in capture order.
    """
    # Vary only the capture time, keeping the request and response identical.
    discovery = Discovery()
    for second in seconds:
        entry = {
            "startedDateTime": f"2026-01-01T12:00:{second:02d}Z",
            "request": {"method": "GET", "url": f"{origin}/messages"},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"count": 1}'}},
        }
        discovery.add(entry)

    files = discovery.files("har")
    # Retain distinct filenames for the reordered copies.
    files[filename] = files.pop("capture.har")
    return capture_manifest(discovery, files)


def _har_ids(manifest: Manifest) -> set[str]:
    """Return the IDs of the saved HAR files, or an empty set if none were saved.

    Args:
        manifest: Captured service definitions and their source files.
    """
    har_files = (document for document in manifest.artifacts if document.kind is Kind.HAR)
    return {document.id for document in har_files}


def test_matching_reads_at_different_origins_keep_separate_sources() -> None:
    """Identical paths and times on two hosts produce distinct IDs with only their own HAR references."""
    east_origin = "https://east.example.test"
    west_origin = "https://west.example.test"
    east = _capture_reads("east.har", east_origin, (1,))
    west = _capture_reads("west.har", west_origin, (1,))
    expected_sources = {east_origin: _har_ids(east), west_origin: _har_ids(west)}

    merged = merge_manifests((east, west))

    # Each origin must refer exclusively to its own HAR.
    observed_sources = {}
    exchange_ids = set()
    for service in merged.services:
        origin = service.endpoint.rstrip("/")
        assert service.observation_count == 1, f"Expected one read at {origin}, got {service.observation_count}"
        assert service.exchanges is not None, f"Missing evidence at {origin}"
        (exchange,) = service.exchanges
        exchange_ids.add(exchange.id)
        observed_sources[origin] = set(exchange.source_artifacts)

    assert observed_sources == expected_sources, f"Expected one HAR per origin, got {observed_sources}"
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected distinct IDs across origins, got {exchange_ids}"


def test_shared_origin_keeps_graphql_and_rest_observations_separate() -> None:
    """A REST read and a GraphQL request sharing a host each count only their own exchange."""
    discovery = Discovery()
    rest_request = {"method": "GET", "url": "https://example.test/orders"}
    graphql_request = {
        "method": "POST",
        "url": "https://example.test/graphql",
        "postData": {"text": '{"query":"query Orders { orders { id } }"}'},
    }
    discovery.add({"request": rest_request, "response": {"status": 200}})
    discovery.add({"request": graphql_request, "response": {"status": 200}})

    files = discovery.files("har")
    manifest = capture_manifest(discovery, files)

    # A shared host must not duplicate evidence across protocols.
    counts = {service.protocol.value: service.observation_count for service in manifest.services}
    assert counts == {"openapi": 1, "graphql": 1}, f"Expected one exchange per protocol, got {counts}"
    exchange_ids = set()
    for service in manifest.services:
        assert service.exchanges is not None, f"Missing observations for {service.protocol}"
        (exchange,) = service.exchanges
        exchange_ids.add(exchange.id)
    distinct_count = len(exchange_ids)
    assert distinct_count == 2, f"Expected two distinct protocol-specific IDs, got {exchange_ids}"


def test_reversing_merge_preserves_sorted_exchange_inventory() -> None:
    """Overlapping HAR sets preserve independent reads and shared sources in either merge order."""
    first = _capture_reads("first.har", "https://example.test", (1, 2))
    second = _capture_reads("second.har", "https://example.test", (2, 3))

    forward_merge = merge_manifests((first, second))
    reverse_merge = merge_manifests((second, first))

    # Compare both the sorted inventory and the number of sources per read.
    (forward,) = forward_merge.services
    (reverse,) = reverse_merge.services
    assert forward.observation_count == 3, f"Expected three reads after counting the shared read once, got {forward.observation_count}"
    assert forward.exchanges is not None, "The merged service must retain exchange references"
    assert forward.exchanges == reverse.exchanges, "Changing the merge order must preserve the ordered exchanges and sources"
    source_counts = (len(exchange.source_artifacts) for exchange in forward.exchanges)
    observed_counts = sorted(source_counts)
    assert observed_counts == [1, 1, 2], f"Only the overlapping read should have two sources, got {observed_counts}"
