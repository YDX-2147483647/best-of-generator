import logging
from collections import deque
from itertools import batched
from typing import Any, Literal
from urllib.parse import quote, urlparse

import requests
from addict import Dict
from dateutil.parser import parse

from best_of.default_config import MIN_PROJECT_DESC_LENGTH

log = logging.getLogger(__name__)


def is_activated() -> bool:
    # Right now, ecosyste.ms is quite generous. Even without an API key, the API rate limit is sufficient for most best-of lists.
    return True


def _request_json(
    method: Literal["get", "post"],
    url: str,
    /,
    *,
    params: dict | None = None,
    json: dict | None = None,
) -> dict | list | None:
    try:
        response = requests.request(
            method,
            url,
            params=params,
            json=json,
            headers={
                "Accept": "application/json",
                # https://docs.ecosyste.ms/docs/usage/authentication/#polite-pool
                # As of 2026-12, polite pooling does not really increase the rate limit.
                # It is still better to provide contact info, however.
                "User-Agent": "https://github.com/YDX-2147483647/best-of-generator/blob/best-of-bits/src/best_of/integrations/libio_integration.py",
            },
        )
        if response.status_code == 404:
            # Hide 404 errors, because they are common for new projects
            return None
        response.raise_for_status()
        return response.json()
    except requests.RequestException as ex:
        log.warning(
            f"Unable to request ecosyste.ms API: {url = } {params = }", exc_info=ex
        )
        return None


def _as_purl(package_manager: str, package_id: str, /) -> str | None:
    """Convert best-of IDs to [Package-URLs](https://packageurl.org).

    Returns `None` if not supported by https://packages.ecosyste.ms.
    """
    match package_manager:
        # https://packageurl.org/docs/purl/how-to-build
        # `@` in `package_id` should be percent-encoded as `%40`
        case "cargo" | "npm" | "pypi" | "maven":
            return f"pkg:{package_manager}/{quote(package_id)}"
        case "go":
            return f"pkg:golang/{quote(package_id)}"
        case "github" | "gitlab" | "gitee" | "codeberg":
            # Include only packages, not repos
            return
        case _:
            # greasy_fork etc. are not supported
            return


_prefetch_cache = None


def prefetch_packages(projects: list[dict[str, Any]], /) -> None:
    """Bulk lookup packages in various ecosystems and cache the result."""
    global _prefetch_cache

    purls: deque[str] = deque()
    for project in projects:
        for key, value in project.items():
            if (
                key.endswith("_id")
                and (purl := _as_purl(key.removesuffix("_id"), value)) is not None
            ):
                purls.append(purl)

    _prefetch_cache = {}

    # Fetch in batches, because maximum 100 PURLs allowed per request
    for batch in batched(purls, 100):
        response = _request_json(
            "post",
            "https://packages.ecosyste.ms/api/v1/packages/bulk_lookup",
            json={"purls": batch},
        )
        assert response is not None, (
            f"Failed to prefetch {len(batch)} packages from ecosyste.ms."
        )
        for info in response:
            _prefetch_cache[info["purl"]] = info


def _load_package(package_manager: str, package_id: str, /) -> dict | None:
    """Load the pre-fetched data for a package."""
    assert _prefetch_cache is not None
    if (purl := _as_purl(package_manager, package_id)) is not None:
        return _prefetch_cache.get(purl, None)


def update_package_via_libio(
    package_manager: str, project_info: Dict, package_info: Dict | None = None
) -> None:
    if not project_info:
        return

    if not package_info:
        package_id = package_manager + "_id"
        try:
            package_data = _load_package(package_manager, project_info[package_id])

            if not package_data:
                log.info(
                    "Unable to find "
                    + package_manager
                    + " package: "
                    + project_info[package_id]
                )
                return

            package_info = Dict(package_data)
        except Exception as ex:
            log.info(
                "Unable to request "
                + package_manager
                + " info from ecosyste.ms: "
                + project_info[package_id],
                exc_info=ex,
            )
            return

    if not project_info.homepage:
        if package_info.homepage and package_info.homepage.lower() != "unknown":
            project_info.homepage = package_info.homepage
        elif (
            package_info.repository_url
            and package_info.repository_url.lower() != "unknown"
        ):
            project_info.homepage = package_info.repository_url
        elif (
            package_info.registry_url and package_info.registry_url.lower() != "unknown"
        ):
            project_info.homepage = package_info.registry_url

    if not project_info.name and package_info.name:
        project_info.name = package_info.name

    if not project_info.github_id and package_info.repository_url:
        if (
            "github" in package_info.repository_url
            and urlparse(package_info.repository_url).path
        ):
            project_info.github_id = urlparse(package_info.repository_url).path.strip(
                "/"
            )
            project_info.github_url = package_info.repository_url

    if not project_info.license and package_info.normalized_licenses:
        if len(package_info.normalized_licenses) > 1:
            log.info("Package " + package_info.name + " has more than one license.")
        # Always take the first license
        project_info.license = package_info.normalized_licenses[0]
        if project_info.license.lower() == "other":
            # if licenses is other, set to None
            project_info.license = None

    if package_info.latest_release_published_at:
        try:
            updated_at = parse(
                str(package_info.latest_release_published_at), ignoretz=True
            )
            if not project_info.updated_at:
                project_info.updated_at = updated_at
            elif project_info.updated_at < updated_at:
                # always use the latest available date
                project_info.updated_at = updated_at

            # Set package manager specific publish date
            release_key = package_manager + "_latest_release_published_at"
            if (
                release_key not in project_info
                or project_info[release_key] < updated_at
            ):
                # always use the latest available date
                project_info[release_key] = updated_at

            # Set global publish date
            # The word _stable_ here is meaningless. It was inherited from the old Libraries.io API.
            if (
                not project_info.latest_stable_release_published_at
                or project_info.latest_stable_release_published_at < updated_at
            ):
                # always use the latest available date
                project_info.latest_stable_release_published_at = updated_at
                project_info.latest_stable_release_number = str(
                    package_info.latest_release_number
                )
        except Exception as ex:
            log.warning(
                "Failed to parse timestamp: "
                + str(package_info.latest_release_published_at),
                exc_info=ex,
            )

    if package_info.versions_count:
        # Number of released versions
        release_count = int(package_info.versions_count)
        if not project_info.release_count:
            project_info.release_count = release_count
        elif int(project_info.release_count) < release_count:
            # always use the highest number
            project_info.release_count = release_count

    if package_info.repo_metadata and package_info.repo_metadata.stargazers_count:
        star_count = int(package_info.repo_metadata.stargazers_count)
        if not project_info.star_count:
            project_info.star_count = star_count
        elif int(project_info.star_count) < star_count:
            # always use the highest number
            project_info.star_count = star_count

    if package_info.repo_metadata and package_info.repo_metadata.forks_count:
        fork_count = int(package_info.repo_metadata.forks_count)
        if not project_info.fork_count:
            project_info.fork_count = fork_count
        elif int(project_info.fork_count) < fork_count:
            # always use the highest number
            project_info.fork_count = fork_count

    if package_info.dependent_repos_count or package_info.dependent_packages_count:
        dependent_project_count = 0

        if package_info.dependent_repos_count:
            dependent_project_count += int(package_info.dependent_repos_count)

        if package_info.dependent_packages_count:
            dependent_project_count += int(package_info.dependent_packages_count)

        if not project_info.dependent_project_count:
            project_info.dependent_project_count = 0
        project_info.dependent_project_count += dependent_project_count

        # Add for project manager
        project_info[package_manager + "_dependent_project_count"] = (
            dependent_project_count
        )

    if (
        not project_info.description
        or len(project_info.description) < MIN_PROJECT_DESC_LENGTH
    ) and package_info.description:
        project_info.description = package_info.description


def update_repo_via_libio(project_info: Dict) -> None:
    if not project_info.github_id:
        return

    if "/" not in project_info.github_id:
        log.info("The GitHub project id is not valid: " + project_info.github_id)
        return

    if not is_activated():
        # ecosyste.ms not activated
        return

    try:
        github_info = _request_json(
            "get",
            "https://repos.ecosyste.ms/api/v1/repositories/lookup",
            params={"purl": f"pkg:github/{project_info.github_id}"},
        )

        if not github_info:
            log.info(
                "Unable to find GitHub repo via ecosyste.ms: "
                + project_info.github_id
                + ". This might also happen if the repo is quite new, was recently renamed, or has very few stars."
            )
            return

        github_info = Dict(github_info)
    except Exception as ex:
        log.info(
            "Unable to request GitHub repo info from ecosyste.ms: "
            + project_info.github_id,
            exc_info=ex,
        )
        return

    if not project_info.github_url:
        project_info.github_url = project_info.html_url or (
            "https://github.com/" + project_info.github_id
        )

    if not project_info.homepage:
        project_info.homepage = github_info.homepage or project_info.github_url

    if (
        not project_info.license
        and github_info.license
        and github_info.license.lower() != "other"
    ):
        # some unknown licenses are returned as other
        project_info.license = github_info.license

    if github_info.created_at:
        try:
            created_at = parse(str(github_info.created_at), ignoretz=True)
            if not project_info.created_at:
                project_info.created_at = created_at
            elif project_info.created_at > created_at:
                # always use the oldest available date
                project_info.created_at = created_at
        except Exception as ex:
            log.warning(
                "Failed to parse timestamp: " + str(github_info.created_at), exc_info=ex
            )
    # pushed_at is the last github push, updated_at is the last sync?
    if github_info.pushed_at:
        try:
            updated_at = parse(str(github_info.pushed_at), ignoretz=True)
            if not project_info.updated_at:
                project_info.updated_at = updated_at
            elif project_info.updated_at < updated_at:
                # always use the latest available date
                project_info.updated_at = updated_at
        except Exception as ex:
            log.warning(
                "Failed to parse timestamp: " + str(github_info.pushed_at), exc_info=ex
            )

    if github_info.forks_count:
        fork_count = int(github_info.forks_count)
        if not project_info.fork_count:
            project_info.fork_count = fork_count
        elif int(project_info.fork_count) < fork_count:
            # always use the highest number
            project_info.fork_count = fork_count

    if github_info.open_issues_count:
        open_issue_count = int(github_info.open_issues_count)
        if not project_info.open_issue_count:
            project_info.open_issue_count = open_issue_count
        elif int(project_info.open_issue_count) < open_issue_count:
            # always use the highest number
            project_info.open_issue_count = open_issue_count

    if github_info.stargazers_count:
        star_count = int(github_info.stargazers_count)
        if not project_info.star_count:
            project_info.star_count = star_count
        elif int(project_info.star_count) < star_count:
            # always use the highest number
            project_info.star_count = star_count

    if (
        not project_info.description
        or len(project_info.description) < MIN_PROJECT_DESC_LENGTH
    ) and github_info.description:
        project_info.description = github_info.description
