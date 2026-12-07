"""Python command for website client generation."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from .browser import BrowserError, BrowserSession, origin
from .capture import NetworkCapture
from .discovery import DEFAULT_MAX_ENTRIES, MAX_CAPTURE_ENTRIES, import_har, new_output, publish
from .exploration import DEFAULT_EXPLORE_SECONDS, DEFAULT_MAX_ACTIONS, DEFAULT_MAX_DEPTH, DEFAULT_MAX_PAGES
from .self_discovery import DEFAULT_MAX_PROBES, DEFAULT_OBSERVE_SECONDS

if TYPE_CHECKING:
    from .browser import LoginConfirmation
    from .login_capture import LoginCaptureResult
    from .page_link import PageLink


def main(
    args: Sequence[str] | None = None,
    *,
    default_explore_seconds: int = DEFAULT_EXPLORE_SECONDS,
    default_max_actions: int = DEFAULT_MAX_ACTIONS,
    default_max_depth: int = DEFAULT_MAX_DEPTH,
    default_max_entries: int = DEFAULT_MAX_ENTRIES,
    default_max_pages: int = DEFAULT_MAX_PAGES,
    default_max_probes: int = DEFAULT_MAX_PROBES,
    default_observe_seconds: int = DEFAULT_OBSERVE_SECONDS,
    max_capture_entries: int = MAX_CAPTURE_ENTRIES,
) -> int:
    """Parse website discovery and offline pipeline commands and dispatch the selected workflow.

    Args:
        args: Command arguments without the program name. Omit to read the process arguments.
        default_explore_seconds: Default exploration duration in seconds.
        default_max_actions: Default maximum number of exploration actions.
        default_max_depth: Default maximum link depth for exploration.
        default_max_entries: Default number of requests to retain in a capture.
        default_max_pages: Default maximum number of pages to explore.
        default_max_probes: Default maximum number of schema probes.
        default_observe_seconds: Default time in seconds to observe a page.
        max_capture_entries: Upper limit on requests retained in a capture.
    """
    parser = argparse.ArgumentParser(
        prog="website-client",
        description="Discover website endpoints from a logged-in browser or existing HAR; generate Python clients from standard definitions.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser(
        "login",
        aliases=["discover-link"],
        help="Sign in and generate a client for observed JSON reads and one dashboard link.",
        description="Open a temporary browser, sign in and complete verification codes there, "
        "then press Enter in the terminal when the dashboard is ready. The command selects one "
        "eligible link and records natural JSON reads. It closes the temporary browser and "
        "does not save its browser profile. Supported JSON reads reuse only this site's "
        "confirmed session in a private directory outside the package. "
        "A working login client is written before the browser opens. Ctrl+C cancels.",
    )
    login.add_argument("--url", required=True, help="HTTPS address of the website to sign into.")
    login.add_argument("--output", help="New directory for the login client (default: a new directory under ~/website-clients).")
    login.add_argument("--browser", choices=["chrome", "chromium"], default="chrome")
    login.add_argument("--profile", help="Private directory for this site's reusable session, outside the generated package.")
    login.add_argument(
        "--browser-path",
        help="Absolute path to an installed browser executable, if needed.",
    )
    discover = commands.add_parser(
        "discover",
        help="Find schemas or capture traffic after login, or import a HAR offline.",
        description="With --url, sign in and press Enter in the terminal. For manual capture, reload the page, "
        "browse in the same tab, then press Enter again to save and close. For automatic capture, "
        "choose --auto or --explore. With --har, read a saved browser network archive offline.",
    )
    source = discover.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="HTTPS website to open for manual login, then capture.")
    source.add_argument("--har", help="Existing HAR file to analyze offline, up to 32 MiB.")
    discover.add_argument("--output", required=True, help="New output directory; its parent must exist.")
    discover.add_argument(
        "--max-entries",
        type=int,
        default=default_max_entries,
        help="Maximum retained requests, 1 to 10000 (default 1000).",
    )
    discover.add_argument("--browser", choices=["chrome", "chromium"])
    discover.add_argument("--browser-path")
    discover.add_argument(
        "--auto",
        action="store_true",
        help="Scan the starting page. Reload it, observe its requests, check for API definitions, then save and close automatically.",
    )
    discover.add_argument(
        "--max-probes",
        type=int,
        help="Automatic discovery request limit, 1 to 30 (default 12).",
    )
    discover.add_argument(
        "--observe-seconds",
        type=int,
        help="Observe traffic after reloading for 1 to 30 seconds (default 5).",
    )
    discover.add_argument(
        "--graphql-endpoint",
        action="append",
        default=[],
        help="Explicit HTTPS endpoint to introspect with --auto; repeat for multiple endpoints.",
    )
    discover.add_argument(
        "--explore",
        action="store_true",
        help="Follow eligible links and controls without submitting forms. When the walk ends, check for API definitions, then save and close automatically.",
    )
    discover.add_argument("--max-pages", type=int, help="Exploration page limit, 1 to 100 (default 20).")
    discover.add_argument(
        "--max-actions",
        type=int,
        help="Exploration control-click limit, 1 to 500 (default 60).",
    )
    discover.add_argument("--max-depth", type=int, help="Exploration link depth, 0 to 10 (default 3).")
    discover.add_argument(
        "--explore-seconds",
        type=int,
        help="Exploration time limit, 1 to 1800 seconds (default 120).",
    )
    discover.add_argument(
        "--emit-manifest",
        "--emit-bundle",
        dest="emit_bundle",
        action="store_true",
        help="Write the complete discovery manifest JSON to stdout for command chaining. Also saves manifest.json in --output. --emit-bundle is an alias.",
    )
    generate_command = commands.add_parser(
        "generate",
        help="Generate a Python client from captured operations or definitions.",
        description="Generate from captured requests and operations. GraphQL documents work without a schema; an optional schema enables Ariadne Codegen models. HTTP definitions use openapi-python-client. Sends no API requests.",
    )
    definition = generate_command.add_mutually_exclusive_group(required=True)
    definition.add_argument(
        "--openapi",
        help="Local OpenAPI 3.0/3.1 JSON or YAML file with bundled references.",
    )
    definition.add_argument(
        "--graphql-schema",
        help="Local GraphQL schema SDL or complete introspection JSON.",
    )
    generate_command.add_argument(
        "--operations",
        help="GraphQL operation document, required with --graphql-schema.",
    )
    generate_command.add_argument(
        "--output",
        required=True,
        help="New output directory for the standalone package.",
    )
    generate_command.add_argument(
        "--name",
        default="service-client",
        help="Generated package and CLI name, lowercase with hyphens (default service-client).",
    )
    from .pipeline import add_commands, generate_bundle, run_offline

    add_commands(commands, generate_command, definition)
    options = parser.parse_args(args)
    try:
        if options.command in {"normalize", "import"}:
            run_offline(options)
            return 0
        if options.command == "generate":
            if options.bundle:
                if options.operations:
                    raise BrowserError("--operations is not used with --bundle; bind operations during normalization.")
                report = generate_bundle(
                    options.bundle,
                    options.output,
                    options.name,
                    options.service,
                    options.allow_inferred,
                )
                print(json.dumps(report))
                return 0
            if options.service or options.allow_inferred:
                raise BrowserError("--service and --allow-inferred require --bundle.")
            from .generation import generate

            if options.openapi and options.operations:
                raise BrowserError("--operations is only used with --graphql-schema.")
            report = generate(
                options.output,
                options.name,
                options.openapi,
                options.graphql_schema,
                options.operations,
            )
            print(json.dumps(report))
            return 0
        if options.command == "discover":
            exploration_options = None
            if options.explore:
                from .exploration import SiteExplorer, validate_exploration

                if options.observe_seconds is not None:
                    raise BrowserError("--observe-seconds is for the starting-page --auto scan. Use --explore-seconds for exploration.")
                options.auto = True
                exploration_options = {
                    "max_pages": options.max_pages if options.max_pages is not None else default_max_pages,
                    "max_actions": options.max_actions if options.max_actions is not None else default_max_actions,
                    "max_depth": options.max_depth if options.max_depth is not None else default_max_depth,
                    "duration_seconds": options.explore_seconds if options.explore_seconds is not None else default_explore_seconds,
                }
                validate_exploration(**exploration_options)
            elif any(
                value is not None
                for value in (
                    options.max_pages,
                    options.max_actions,
                    options.max_depth,
                    options.explore_seconds,
                )
            ):
                raise BrowserError("Page, action, depth and exploration time options require --explore.")
            output = new_output(options.output)
            automatic_report = None
            if not 1 <= options.max_entries <= max_capture_entries:
                raise BrowserError("--max-entries must be between 1 and 10000.")
            if options.auto and options.har:
                raise BrowserError("--auto requires --url; HAR import stays offline.")
            if not options.auto and (options.max_probes is not None or options.observe_seconds is not None or options.graphql_endpoint):
                raise BrowserError("Probe and observation options require --auto.")
            if options.auto:
                from .self_discovery import DiscoveryObserver, SelfDiscovery, validate_settings

                max_probes = options.max_probes if options.max_probes is not None else default_max_probes
                observe_seconds = options.observe_seconds if options.observe_seconds is not None else default_observe_seconds
                validate_settings(max_probes, observe_seconds, options.graphql_endpoint)
                observer = DiscoveryObserver(options.url)
            if options.har:
                if options.browser or options.browser_path:
                    raise BrowserError("Browser options cannot be combined with --har.")
                result = import_har(options.har, options.max_entries)
            else:
                origin(options.url)
                if not sys.stdin.isatty():
                    raise BrowserError("Browser discovery requires an interactive terminal, without piped input.")
                with BrowserSession(
                    options.url,
                    options.browser or "chrome",
                    options.browser_path,
                    on_event=observer.event if options.auto else None,
                    block_service_workers=options.explore,
                ) as session:
                    session.confirm_login(
                        prompt="Log in and return to the requested website. Press Enter here to start "
                        + ("discovery" if options.auto else "capture")
                        + ". Ctrl+C cancels."
                    )
                    if options.auto:
                        print(
                            "Discovering service definitions. No captured business operation will be replayed.",
                            file=sys.stderr,
                            flush=True,
                        )
                        explorer = SiteExplorer(session, **exploration_options) if options.explore else None
                        if explorer is not None:
                            explorer.prepare()
                        result, automatic_report = SelfDiscovery(
                            session,
                            observer,
                            options.max_entries,
                            max_probes,
                            observe_seconds,
                            options.graphql_endpoint,
                            explorer=explorer,
                        ).run()
                    else:
                        result = NetworkCapture(session, options.max_entries).run()
            if not result.entries:
                raise BrowserError("No eligible requests were found. Reload and browse after capture starts, or check the HAR source.")
            files = result.files("har" if options.har else "browser", sign_in_url=options.url)
            if automatic_report is not None:
                files["self-discovery.json"] = json.dumps(automatic_report, indent=2) + "\n"
            if automatic_report is not None and "exploration" in automatic_report:
                files["exploration.json"] = json.dumps(automatic_report["exploration"], indent=2) + "\n"
            from .bundle_capture import capture_manifest
            from .discovery_manifest import encoded

            manifest = capture_manifest(result, files)
            files["manifest.json"] = encoded(manifest.to_dict())
            publish(output, files)
            if options.emit_bundle:
                sys.stdout.write(files["manifest.json"])
                return 0
            print(
                json.dumps(
                    {
                        "harEntries": len(result.entries),
                        "endpoints": len(result.endpoints),
                        "omitted": result.omitted,
                        "files": sorted(files),
                        "liveVerified": False,
                        "clientGenerated": False,
                        "manifest": str(output / "manifest.json"),
                        "bundleVersion": manifest.version,
                    }
                )
            )
            return 0
        return login_and_generate(options)
    except KeyboardInterrupt:
        print("Command cancelled. The temporary browser was closed.", file=sys.stderr)
        return 130
    except BrowserError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print(
            "Command failed. Check the inputs and use a new output directory before retrying.",
            file=sys.stderr,
        )
        return 1


def login_and_generate(options):
    """Leave a runnable client, then infer the dashboard's natural JSON reads."""
    from .login_generation import default_login_output, generate_login_client, project_snapshot, upgrade_login_client

    output = new_output(options.output or default_login_output())
    report = generate_login_client(options.url, output)
    print(f"Login client written to {output}", file=sys.stderr, flush=True)
    origin(options.url)
    if not sys.stdin.isatty():
        raise BrowserError("Login requires an interactive terminal, without piped input.")

    initial = project_snapshot(output)
    result, link, captured = _capture_login(options, output)
    if captured.definition is not None or link is not None:
        report = upgrade_login_client(
            options.url,
            output,
            link,
            initial,
            definition=captured.definition,
            evidence=captured.evidence,
        )
    print(
        json.dumps(
            {
                **result,
                "sessionClosed": True,
                "clientGenerated": True,
                "linkedPath": link.path if link else None,
                "operations": report["operations"],
            }
        )
    )
    return 0


def _capture_login(options: argparse.Namespace, output: Path) -> "tuple[LoginConfirmation, PageLink | None, LoginCaptureResult]":
    """Observe a fresh sign-in and save state when capture yields supported JSON reads.

    Args:
        options: Parsed login arguments with the website URL, browser, browser
            path and optional private profile path.
        output: Directory where the login client has already been written.

    Returns:
        The terminal confirmation dictionary, the first eligible page link or
        None, and the capture result, in that order. The capture result holds
        an inferred REST definition and sanitized evidence when supported JSON
        reads were found. Otherwise it has no definition and empty evidence.
    """
    from .login_capture import LoginCapture
    from .page_link import first_page_link
    from .runtime_profile import profile_directory

    profile = profile_directory(options.url, options.profile)
    resolved_profile = profile.resolve()
    if resolved_profile == output.resolve() or resolved_profile in output.resolve().parents or output.resolve() in resolved_profile.parents:
        raise BrowserError("Keep the private session profile outside the generated client directory.")
    session = BrowserSession(
        options.url,
        options.browser,
        options.browser_path or os.environ.get("WEBSITE_CLIENT_BROWSER_PATH"),
    )
    capture = LoginCapture(session)
    session.observe_network(capture.event)
    with session:
        result = session.confirm_login()
        document_url, anchor_values = session.dashboard_links()
        # The browser snapshot holds the document URL first and the anchor list second.
        dashboard_url = cast(str, document_url)
        hrefs = (value for value in cast(list[object], anchor_values) if isinstance(value, str))
        link = first_page_link(options.url, dashboard_url, hrefs)
        capture.follow_next()
        captured = capture.finish()
        if captured.definition is not None:
            session.save_session_state(profile)

    return result, link, captured


def entrypoint():
    """Run the installed website-client command and propagate its exit status."""
    sys.exit(main())


if __name__ == "__main__":
    entrypoint()
