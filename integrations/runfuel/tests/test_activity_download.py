from types import SimpleNamespace
from unittest.mock import Mock

from garminconnect import Garmin

from runfuel.providers.garmin.auth import _download_activity_with_diagnostics


class FakeResponse:
    status_code = 200
    headers = {
        "Content-Type": "application/zip",
        "Content-Encoding": "identity",
    }
    url = "https://connect.garmin.com/download-service/files/activity/42?private=query-secret"
    history = [object()]
    content = b"PK\x03\x04archive-data"


def test_download_requests_original_format_and_captures_safe_http_metadata():
    response = FakeResponse()
    original_request = Mock(return_value=response)
    session = SimpleNamespace(request=original_request)
    transport = SimpleNamespace(_api_session=session)
    garmin = SimpleNamespace(client=transport)
    calls = []

    def download_activity(activity_id, *, dl_fmt):
        calls.append((activity_id, dl_fmt))
        return session.request(
            "GET",
            "https://connect.garmin.com/download-service/files/activity/42?private=query-secret",
        ).content

    adapter = SimpleNamespace(client=garmin, download_activity=download_activity)

    result = _download_activity_with_diagnostics(adapter, 42)

    assert calls == [(42, Garmin.ActivityDownloadFormat.ORIGINAL)]
    assert result["body"] == response.content
    assert result["http_status"] == 200
    assert result["content_type"] == "application/zip"
    assert result["content_encoding"] == "identity"
    assert result["body_length"] == len(response.content)
    assert result["body_prefix_hex"] == response.content[:8].hex()
    assert result["url_path"] == "/download-service/files/activity/42"
    assert result["redirected"] is True
    assert result["redirect_count"] == 1
    assert "query-secret" not in str(result)
    assert session.request is original_request
