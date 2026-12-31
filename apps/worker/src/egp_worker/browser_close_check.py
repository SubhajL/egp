"""Browser-driven close-check sweep for existing projects."""

from __future__ import annotations

try:
    from playwright.sync_api import sync_playwright
except (
    ModuleNotFoundError
):  # pragma: no cover - exercised in CI import environments without Playwright

    def sync_playwright():
        raise ModuleNotFoundError("playwright is required for live browser close checks")


from egp_shared_types.enums import DiscoveryPaginationOutcome

from .browser_discovery import (
    DOCUMENT_COLLECTION_FAILED,
    DOCUMENT_COLLECTION_FAILED_REASON,
    DOCUMENT_COLLECTION_TIMEOUT,
    DOCUMENT_COLLECTION_TIMEOUT_REASON,
    MAIN_PAGE_URL,
    SEARCH_URL,
    BrowserDiscoverySettings,
    PaginationScanError,
    ResultsColumnsError,
    SearchFailureReason,
    SearchPageStateError,
    SearchStage,
    _build_source_page_text,
    _classify_unready_page_reason,
    _logged_sleep,
    _open_project_from_results_cell,
    _project_downloaded_documents_to_payload,
    advance_results_page,
    clear_search,
    connect_playwright_to_chrome,
    ensure_search_page_ready,
    find_results_table,
    get_results_rows,
    install_allowed_navigation_fence,
    is_no_results_page,
    launch_real_chrome,
    resolve_results_columns,
    safe_shutdown,
    search_keyword,
    wait_for_cloudflare_or_operator,
)
from .browser_downloads import collect_downloaded_documents


def crawl_live_close_check(
    *,
    projects: list[dict[str, object]],
    settings: BrowserDiscoverySettings | None = None,
    include_documents: bool = False,
) -> list[dict[str, object]]:
    resolved_settings = settings or BrowserDiscoverySettings()
    if not projects:
        return []

    pw = None
    browser = None
    chrome_proc = None
    page = None
    uninstall_fence = None
    observations: list[dict[str, object]] = []
    try:
        chrome_proc = launch_real_chrome(resolved_settings, clear_singleton_locks=True)
        pw = sync_playwright().start()
        browser, page = connect_playwright_to_chrome(pw, resolved_settings)
        uninstall_fence = install_allowed_navigation_fence(page)
        page.goto(
            MAIN_PAGE_URL,
            wait_until="domcontentloaded",
            timeout=resolved_settings.nav_timeout_ms,
        )
        _logged_sleep(3)
        ensure_search_page_ready(
            page,
            resolved_settings,
            require_search_controls=False,
            stage=SearchStage.LANDING,
        )
        page.goto(
            SEARCH_URL,
            wait_until="domcontentloaded",
            timeout=resolved_settings.nav_timeout_ms,
        )
        _logged_sleep(5)
        ensure_search_page_ready(
            page,
            resolved_settings,
            require_search_controls=True,
            stage=SearchStage.CONTROLS,
        )

        for index, project in enumerate(projects):
            if index > 0:
                clear_search(page, resolved_settings)
            observation = _search_and_observe_project(
                page,
                project=project,
                settings=resolved_settings,
                include_documents=include_documents,
            )
            if observation is not None:
                observations.append(observation)
        return observations
    finally:
        if uninstall_fence is not None:
            try:
                uninstall_fence()
            except Exception:
                pass
        safe_shutdown(browser=browser, pw=pw, chrome_proc=chrome_proc)


def _search_and_observe_project(
    page,
    *,
    project: dict[str, object],
    settings: BrowserDiscoverySettings,
    include_documents: bool = False,
):
    term = str(project.get("project_number") or project.get("project_name") or "").strip()
    if not term:
        return None
    verified = search_keyword(page, term, settings)
    if (verified is not None and verified.state == "no_results") or is_no_results_page(page):
        return None

    page_number = 1
    while page_number <= settings.max_pages_per_keyword:
        match = _find_matching_result_on_page(page, project=project, strict_table=True)
        if match is not None:
            observation, cells = match
            if include_documents:
                observation = _collect_documents_for_observation(
                    page,
                    project=project,
                    observation=observation,
                    cells=cells,
                    settings=settings,
                )
            return observation
        advance = advance_results_page(
            page,
            settings,
            page_num=page_number,
            expected_scope=term,
        )
        if advance.outcome is DiscoveryPaginationOutcome.ADVANCED:
            if advance.next_page_num != page_number + 1:
                raise SearchPageStateError(
                    f"close-check pagination jumped from page {page_number} to {advance.next_page_num}",
                    reason=SearchFailureReason.PAGINATION_PROGRESS_INVALID,
                    stage=SearchStage.PAGINATION,
                )
            page_number = advance.next_page_num
            continue
        if advance.outcome in {
            DiscoveryPaginationOutcome.NEXT_CONTROL_ABSENT,
            DiscoveryPaginationOutcome.NEXT_CONTROL_DISABLED,
            DiscoveryPaginationOutcome.MAX_PAGES_REACHED,
        }:
            return None
        raise PaginationScanError(outcome=advance.outcome)
    return None


def _find_matching_observation_on_page(
    page, *, project: dict[str, object]
) -> dict[str, object] | None:
    match = _find_matching_result_on_page(page, project=project)
    return match[0] if match is not None else None


def _find_matching_result_on_page(
    page,
    *,
    project: dict[str, object],
    strict_table: bool = False,
) -> tuple[dict[str, object], list] | None:
    expected_number = str(project.get("project_number") or "").strip()
    expected_name = str(project.get("project_name") or "").strip()
    table = find_results_table(page)
    if table is None:
        if strict_table:
            raise SearchPageStateError(
                "close-check results table missing",
                reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=SearchStage.RESULTS,
            )
        return None
    try:
        columns = resolve_results_columns(table)
    except ResultsColumnsError as exc:
        if strict_table:
            raise SearchPageStateError(
                str(exc),
                reason=SearchFailureReason.RESULTS_SCHEMA_MISMATCH,
                stage=SearchStage.RESULTS,
            ) from exc
        return None
    name_index = columns["project_name"]
    status_index = columns["status"]
    max_index = max(name_index, status_index)
    for row in get_results_rows(page):
        cells = row.query_selector_all("td")
        if len(cells) <= max_index:
            continue
        search_name = cells[name_index].inner_text().strip()
        status_text = cells[status_index].inner_text().strip()
        if expected_number:
            if expected_number in row.inner_text():
                return (
                    _build_observation(
                        project=project,
                        expected_number=expected_number,
                        expected_name=expected_name,
                        search_name=search_name,
                        status_text=status_text,
                    ),
                    cells,
                )
            continue
        if expected_name and expected_name in search_name:
            return (
                _build_observation(
                    project=project,
                    expected_number=expected_number,
                    expected_name=expected_name,
                    search_name=search_name,
                    status_text=status_text,
                ),
                cells,
            )
    return None


def _build_observation(
    *,
    project: dict[str, object],
    expected_number: str,
    expected_name: str,
    search_name: str,
    status_text: str,
) -> dict[str, object]:
    return {
        "project_id": str(project["project_id"]),
        "source_status_text": status_text,
        "search_name": search_name,
        "raw_snapshot": {
            "project_number": expected_number,
            "project_name": expected_name,
            "search_name": search_name,
            "source_status_text": status_text,
        },
    }


def _collect_documents_for_observation(
    page,
    *,
    project: dict[str, object],
    observation: dict[str, object],
    cells: list,
    settings: BrowserDiscoverySettings,
) -> dict[str, object]:
    table = find_results_table(page)
    view_index: int | None = None
    if table is not None:
        try:
            view_index = resolve_results_columns(table)["view"]
        except ResultsColumnsError:
            view_index = None
    if (
        view_index is None
        or len(cells) <= view_index
        or not _open_project_from_results_cell(page, cells[view_index])
    ):
        return _project_downloaded_documents_to_payload(
            observation,
            [],
            include_collection_status=True,
            status_override=DOCUMENT_COLLECTION_FAILED,
            reason_override="project_detail_open_failed",
        )
    primary_failed = False
    try:
        try:
            downloaded_documents = collect_downloaded_documents(
                page,
                source_status_text=str(observation.get("source_status_text") or ""),
                source_page_text=_build_source_page_text(page),
                project_state=(
                    str(project["project_state"])
                    if project.get("project_state") is not None
                    else None
                ),
            )
        except TimeoutError as exc:
            return _project_downloaded_documents_to_payload(
                observation,
                [],
                include_collection_status=True,
                status_override=DOCUMENT_COLLECTION_TIMEOUT,
                reason_override=DOCUMENT_COLLECTION_TIMEOUT_REASON,
                error_override=str(exc),
            )
        except Exception as exc:
            return _project_downloaded_documents_to_payload(
                observation,
                [],
                include_collection_status=True,
                status_override=DOCUMENT_COLLECTION_FAILED,
                reason_override=DOCUMENT_COLLECTION_FAILED_REASON,
                error_override=str(exc),
            )
        updated = _project_downloaded_documents_to_payload(
            observation,
            downloaded_documents,
            include_collection_status=True,
        )
        return updated
    except BaseException:
        primary_failed = True
        raise
    finally:
        try:
            page.goto(
                SEARCH_URL,
                wait_until="domcontentloaded",
                timeout=settings.nav_timeout_ms,
            )
            _logged_sleep(1)
            if not wait_for_cloudflare_or_operator(
                page,
                settings,
                require_search_controls=True,
            ):
                reason, msg = _classify_unready_page_reason(page, require_search_controls=True)
                raise SearchPageStateError(
                    msg,
                    reason=reason,
                    stage=SearchStage.CONTROLS,
                )
        except Exception:
            if not primary_failed:
                raise
