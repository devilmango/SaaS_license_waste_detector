"""Read-only usage telemetry imports for Microsoft 365 and Atlassian Cloud."""

from __future__ import annotations

import csv
from datetime import date
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from .connectors import ConnectorError, Microsoft365Connector, _open_with_rate_limit


USAGE_FIELDS = ("employee", "employee_id", "email", "application", "last_login", "usage_count",
                "features_used", "observed_features", "active_days", "usage_window_days")
M365_ACTIVITY = {
    "Exchange": "Exchange Online", "OneDrive": "OneDrive", "SharePoint": "SharePoint Online",
    "Skype for Business": "Skype for Business", "Yammer": "Yammer", "Teams": "Microsoft Teams",
}


def _write_usage(path: Path, rows: list[dict[str, str]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_name = ""
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent,
                                         delete=False) as handle:
            handle_name = handle.name
            writer = csv.DictWriter(handle, fieldnames=USAGE_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        Path(handle_name).replace(path)
    except OSError as exc:
        if handle_name:
            Path(handle_name).unlink(missing_ok=True)
        raise ConnectorError(f"Cannot publish usage telemetry {path}: {exc}") from exc
    return len(rows)


def import_microsoft365_usage(output: Path, *, period: str = "D90") -> int:
    """Import the Graph active-user CSV and normalize per-service last activity."""
    if period not in {"D7", "D30", "D90", "D180"}:
        raise ConnectorError("Microsoft 365 activity period must be D7, D30, D90, or D180")
    connector = Microsoft365Connector.from_environment()
    token = connector._token()
    url = f"https://graph.microsoft.com/v1.0/reports/getOffice365ActiveUserDetail(period='{period}')"

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, new_url):
            return None

    request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "text/csv"})
    try:
        opener = build_opener(NoRedirect())
        try:
            with opener.open(request, timeout=30) as response:
                content = response.read().decode("utf-8-sig")
        except HTTPError as response:
            if response.code != 302:
                raise
            download_url = response.headers.get("Location", "")
            if not download_url.startswith("https://"):
                raise ConnectorError("Microsoft Graph report did not provide a secure download URL")
            # The preauthenticated report URL is intentionally fetched without the Graph bearer token.
            with urlopen(Request(download_url), timeout=30) as download:
                content = download.read().decode("utf-8-sig")
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
        raise ConnectorError(f"Microsoft 365 usage report failed: {type(exc).__name__}") from exc
    rows = []
    for source in csv.DictReader(content.splitlines()):
        upn = (source.get("User Principal Name") or "").strip().casefold()
        if not upn or upn == "#total":
            continue
        products = (source.get("Assigned Products") or "").casefold()
        for service, application in M365_ACTIVITY.items():
            licensed = (source.get(f"Has {service} License") or "").strip().casefold() == "true"
            if not licensed and service.casefold() not in products:
                continue
            last_activity = (source.get(f"{service} Last Activity Date") or "").strip()
            rows.append({"employee": (source.get("Display Name") or "").strip(), "employee_id": "",
                         "email": upn, "application": application, "last_login": last_activity,
                         "usage_count": "1" if last_activity else "0", "features_used": "1" if last_activity else "0",
                         "observed_features": application if last_activity else "", "active_days": "",
                         "usage_window_days": period[1:]})
    if not rows:
        raise ConnectorError("Microsoft 365 usage report contained no licensed users")
    return _write_usage(output, rows)


def _atlassian_get_json(url: str, token: str) -> dict:
    last_error = ""
    for attempt in range(4):
        request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with _open_with_rate_limit(request, "Atlassian Cloud", timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ConnectorError("Atlassian API returned an invalid response")
            return payload
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = type(exc).__name__
            if isinstance(exc, HTTPError) and exc.code not in {429, 500, 502, 503, 504}:
                break
            if attempt < 3:
                time.sleep(min(8, 0.5 * (2 ** attempt)))
    raise ConnectorError(f"Atlassian usage request failed: {last_error or 'unknown error'}")


def import_atlassian_usage(output: Path, identity_map_path: Path | None = None) -> int:
    """Import org users and per-product last-active dates from Atlassian Admin APIs."""
    org_id = os.environ.get("ATLASSIAN_ORG_ID", "").strip()
    token = os.environ.get("ATLASSIAN_API_KEY", "").strip()
    if not org_id or not token:
        raise ConnectorError("Set ATLASSIAN_ORG_ID and ATLASSIAN_API_KEY for Atlassian usage import")
    identity_map = {}
    if identity_map_path:
        try:
            with identity_map_path.open("r", encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    key = (row.get("account_id") or row.get("accountId") or "").strip()
                    if key:
                        identity_map[key] = row
        except OSError as exc:
            raise ConnectorError(f"Cannot read Atlassian identity map: {exc}") from exc
    root = f"https://api.atlassian.com/admin/v1/orgs/{quote(org_id, safe='')}/directory/users"
    users, cursor = [], ""
    while True:
        query = f"?{urlencode({'cursor': cursor})}" if cursor else ""
        page = _atlassian_get_json(root + query, token)
        users.extend(item for item in page.get("data", []) if isinstance(item, dict))
        next_cursor = (page.get("links") or {}).get("next")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = str(next_cursor)
    rows = []
    for user in users:
        account_id = str(user.get("accountId", ""))
        if not account_id:
            continue
        mapping = identity_map.get(account_id, {})
        email = (mapping.get("email") or user.get("email") or "").strip().casefold()
        activity_url = f"{root}/{quote(account_id, safe='')}/last-active-dates"
        cursor = ""
        while True:
            query = f"?{urlencode({'cursor': cursor})}" if cursor else ""
            activity = _atlassian_get_json(activity_url + query, token)
            data = activity.get("data") or {}
            products = data.get("product_access") or []
            for product in products:
                if not isinstance(product, dict):
                    continue
                application = str(product.get("key", "")).strip()
                if not application:
                    continue
                rows.append({"employee": str(mapping.get("employee") or user.get("name", "")),
                             "employee_id": str(mapping.get("employee_id", "")), "email": email,
                             "application": application, "last_login": str(product.get("last_active", "")),
                             "usage_count": "1" if product.get("last_active") else "0",
                             "features_used": "1" if product.get("last_active") else "0",
                             "observed_features": application if product.get("last_active") else "",
                             "active_days": "", "usage_window_days": "90"})
            next_cursor = (activity.get("links") or {}).get("next")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
    if not rows:
        raise ConnectorError("Atlassian organization returned no per-product activity records")
    return _write_usage(output, rows)
