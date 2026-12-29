import io
from unittest.mock import MagicMock, patch

import app  # noqa: F401  # breaks the circular import with storage.s3store
import pytest
from requests.exceptions import HTTPError
from storage import s3store
from storage.s3store import DuplicateFileException, S3StorageManager

MD5 = "5d41402abc4b2a76b9719d911017c592"


def _upload(conflict_text):
    manager = S3StorageManager.__new__(S3StorageManager)
    session = MagicMock()
    manager.s3 = MagicMock()
    manager.collection_api_url = "http://collection-api"
    manager.storage_api_url = "http://storage-api"
    manager.duplicate_file_check = True
    conflict = MagicMock(status_code=409, ok=False, text=conflict_text)
    conflict.raise_for_status.side_effect = HTTPError("409")
    session.put.return_value = conflict
    documents = {
        "new": {"_id": "new", "filename": "song.mp3", "identifiers": ["new"]},
        MD5: {"_id": "old", "filename": "song.mp3", "identifiers": ["old", MD5]},
    }
    with (
        patch.object(S3StorageManager, "session", session),
        patch.object(S3StorageManager, "headers", {}),
        patch.object(
            manager, "_get_mediafile", side_effect=lambda id, **_: dict(documents[id])
        ),
        patch.object(manager, "check_file_exists"),
        patch.object(
            manager, "_S3StorageManager__get_file_mimetype", return_value="audio/mpeg"
        ),
        patch.object(manager, "_S3StorageManager__get_filesize_s3", return_value=5),
        patch.object(manager, "is_metadata_updated", return_value=False),
        patch.object(s3store, "NEW_STORAGE_ENABLED", False),
        patch.object(s3store, "app", MagicMock()),
    ):
        try:
            manager.upload_file(
                io.BytesIO(b"hello"),
                "new",
                "song.mp3",
                {"location": "song.mp3", "bucket": "elody"},
            )
        finally:
            _upload.deleted = [c.args[0] for c in session.delete.call_args_list]


def test_checksum_known_in_database_but_file_missing_is_a_duplicate():
    with pytest.raises(DuplicateFileException) as error:
        _upload(f'W2003 - E11000 duplicate key error dup key: {{ : "{MD5}" }}')
    assert "4009" in str(error.value)
    assert f"existing_file:{MD5}-song.mp3 - " in str(error.value)
    assert _upload.deleted == ["http://collection-api/mediafiles/new"]


def test_other_conflicts_still_fail():
    with pytest.raises(HTTPError):
        _upload('W2003 - E11000 duplicate key error dup key: { : "other" }')
    assert _upload.deleted == []
