from unittest.mock import MagicMock

from app import app
from resources.base_resource import BaseResource


# Stored keys carry an md5 prefix to keep them unique; a download link can ask
# for the file to be saved under a readable name instead.
def download(query=""):
    resource = object.__new__(BaseResource)
    resource.storage = MagicMock()
    resource.storage.download_file.return_value = {
        "content_length": 3,
        "stream": iter([b"zip"]),
    }
    resource.storage.get_stream_generator = lambda stream: stream
    with app.test_request_context(f"/download-with-ticket/abc-Show.zip{query}"):
        return resource._handle_file_download("abc-Show.zip")


def test_saves_the_file_under_the_requested_name():
    response = download("?filename=Boven de wolken-2026.zip")

    assert response.headers["Content-Disposition"] == (
        'attachment; filename="Boven de wolken-2026.zip"'
    )


def test_encodes_a_requested_name_with_non_ascii_characters():
    response = download("?filename=Ça va.zip")

    assert (
        "filename*=UTF-8''%C3%87a%20va.zip" in response.headers["Content-Disposition"]
    )


def test_leaves_the_name_to_the_browser_without_a_requested_name():
    assert "Content-Disposition" not in download().headers


# The name comes from the link, so it can't pick another file type.
def test_keeps_the_stored_files_extension():
    response = download("?filename=Invoice.pdf.exe")

    assert response.headers["Content-Disposition"] == (
        "attachment; filename=Invoice.pdf.exe.zip"
    )


def test_drops_control_characters_from_the_requested_name():
    response = download("?filename=Show%0D%0ASet-Cookie: x.zip")

    assert response.headers["Content-Disposition"] == (
        'attachment; filename="ShowSet-Cookie: x.zip"'
    )
