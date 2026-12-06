"""Tests for the swagger coverage report (scripts/swagger_coverage.py)."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import swagger_coverage as cov  # noqa: E402

API_SOURCE = '''
class Api:
    def get_devices(self):
        return self._request("GET", f"{API_URL}/api/devices", "devices")

    def start_boost(self, device_uid):
        return self._command("POST", f"{API_URL}/api/command/boost/start/{device_uid}", "b", (200,))

    def request_magic_link(self):
        url = f"{API_URL}/api/user/check/{self.email}/{self.mobile_key}/1"
        return self._request("GET", url, "magic_link")

    def lock(self, uid):
        return self._command("PUT", f"{API_URL}/lock/{uid}", "lock", (200,))
'''

SWAGGER = {
    "paths": {
        "/api/devices": {"get": {"summary": "List"}},
        "/api/command/boost/start/{deviceUid}": {"post": {}},
        "/api/user/check/{email}/{mobileKey}/{os}": {"get": {}},
        "/lock/{deviceUid}": {"put": {}},
        "/api/reports/daily/{year}/{month}/{day}": {"get": {"summary": "Daily"}},
        "/api/schedules/{id}": {"delete": {}, "put": {}},
    }
}


def test_implemented_endpoints_pairs_each_method_with_its_url():
    assert cov.implemented_endpoints(API_SOURCE) == {
        ("GET", "/api/devices"): "get_devices",
        ("POST", "/api/command/boost/start/{}"): "start_boost",
        ("GET", "/api/user/check/{}/{}/1"): "request_magic_link",
        ("PUT", "/lock/{}"): "lock",
    }


def test_rows_match_swagger_paths_ignoring_parameter_names_and_literal_segments():
    rows = {(r.method, r.path): r for r in cov.build_rows(SWAGGER, cov.implemented_endpoints(API_SOURCE))}

    assert rows[("GET", "/api/user/check/{email}/{mobileKey}/{os}")].client_method == "request_magic_link"
    assert rows[("PUT", "/lock/{deviceUid}")].client_method == "lock"
    assert rows[("GET", "/api/reports/daily/{year}/{month}/{day}")].client_method is None
    assert rows[("DELETE", "/api/schedules/{id}")].client_method is None


def test_client_calls_to_paths_not_in_swagger_are_reported():
    source = API_SOURCE + '''
    def odd(self):
        return self._request("GET", f"{API_URL}/api/not/in/swagger", "x")
'''
    unknown = cov.unknown_client_endpoints(SWAGGER, cov.implemented_endpoints(source))
    assert unknown == [("GET", "/api/not/in/swagger", "odd")]


def test_markdown_lists_counts_and_every_gap():
    rows = cov.build_rows(SWAGGER, cov.implemented_endpoints(API_SOURCE))
    text = cov.render_markdown(rows, [])

    assert "4 of 7" in text
    assert "| GET | `/api/reports/daily/{year}/{month}/{day}` | Daily | no |" in text
    assert "| GET | `/api/devices` | List | yes (`get_devices`) |" in text


def test_committed_coverage_doc_is_current():
    """docs/coverage.md must be regenerated whenever api.py or the swagger changes."""
    swagger = json.loads((ROOT / "docs" / "swagger.json").read_text())
    source = (ROOT / "custom_components" / "indra" / "api.py").read_text()
    implemented = cov.implemented_endpoints(source)

    expected = cov.render_markdown(
        cov.build_rows(swagger, implemented),
        cov.unknown_client_endpoints(swagger, implemented),
    )

    assert (ROOT / "docs" / "coverage.md").read_text() == expected


def test_every_client_call_exists_in_the_swagger():
    swagger = json.loads((ROOT / "docs" / "swagger.json").read_text())
    source = (ROOT / "custom_components" / "indra" / "api.py").read_text()

    assert cov.unknown_client_endpoints(swagger, cov.implemented_endpoints(source)) == []
