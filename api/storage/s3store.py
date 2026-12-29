import codecs
import hashlib
import io
import mimetypes
import os
import random
import re
from datetime import datetime
from time import sleep
from urllib.parse import urlparse

import app
import boto3
import magic
import requests
from botocore.exceptions import ClientError
from cloudevents.v1.conversion import to_dict
from cloudevents.v1.http import CloudEvent
from constants_storage import TechnicalOrigins
from dateutil import parser
from elody.error_codes import (
    ErrorCode,
    get_alert,
    get_error_code,
    get_read,
    get_write,
)
from elody.exceptions import (
    DuplicateFileException,
    EmptyFileException,
    FileNotFoundException,
    NotFoundException,
)
from elody.util import get_mimetype_from_filename
from flask import g, has_request_context
from humanfriendly import parse_size
from PIL import ExifTags, Image, TiffImagePlugin
from pymediainfo import MediaInfo
from rabbit import get_rabbit
from storage_exceptions import (
    DerivativeConflictException,
    ForbiddenMimetypeException,
    InvalidTextEncodingException,
    MissingBucketnameException,
)
from utils import check_low_prio

# Built-in table only: a fresh MimeTypes() ignores /etc/mime.types, so the
# result does not depend on the container image.
_MIMETYPES = mimetypes.MimeTypes()
_ALLOWED_TEXT_CONTROL_CHARS = {"\t", "\n", "\r", "\f"}


def _looks_like_utf8_text(sample):
    if not sample:
        return False
    try:
        # final=False: the sample is cut at a fixed size and may end in the
        # middle of a multi-byte character
        text = codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)
    except UnicodeDecodeError:
        return False
    # \f is allowed: OCR tools put it between pages. ESC is rejected on purpose,
    # it is used by real plotter/printer formats (HP-GL/2, PCL).
    return not any(
        char < " " and char not in _ALLOWED_TEXT_CONTROL_CHARS for char in text
    )


NEW_STORAGE_ENABLED = os.getenv("NEW_STORAGE_ENABLED", "False") in {
    "true",
    "True",
    True,
}
ROUTING_KEY_PREFIX = os.getenv("ROUTING_KEY_PREFIX", "dams")

CONFLICT_RETRY_ATTEMPTS = 6
# One wait fewer than the attempts: there is no wait after the last attempt
CONFLICT_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0)
OPTIMISTIC_CONCURRENCY_MESSAGE = "Optimistic concurrency failure"


def _parse_etag(value):
    # collection-api compares If-Match with the raw document version, so the
    # quotes and weak prefix that Flask adds to an ETag header must be removed
    if not value:
        return None
    return value.strip().removeprefix("W/").strip('"') or None


Image.MAX_IMAGE_PIXELS = None


class S3StorageManager:
    def __init__(self):
        self.s3 = boto3.resource(
            "s3",
            endpoint_url=os.getenv("MINIO_ENDPOINT"),
            aws_access_key_id=os.getenv("MINIO_ACCESS_KEY"),
            aws_secret_access_key=os.getenv("MINIO_SECRET_KEY"),
        )
        self.collection_api_url = os.getenv("COLLECTION_API_URL")
        self.storage_api_url = os.getenv("STORAGE_API_URL")
        # This manager is a singleton shared by every request thread, so the
        # caller's headers must never live on it. Inside a request they are kept
        # on flask.g (see set_headers); anything outside a request, like the
        # queue consumers, uses this service session.
        self._service_headers = {
            "Authorization": f"Bearer {os.getenv('STATIC_JWT', '').strip()}",
            "X-From-Service": "storage-api",
        }
        self._service_session = requests.Session()
        self._service_session.headers.update(self._service_headers)
        self.duplicate_file_check = os.getenv("DUPLICATE_FILE_CHECK", "True") in {
            True,
            "true",
            "True",
        }
        self.access_control_list = (
            (os.getenv("ACCESS_CONTROL_LIST") or "").lower().strip().split(",")
        )
        self.access_control_type = os.getenv("ACCESS_CONTROL_TYPE", "deny").lower()

    @property
    def headers(self):
        if has_request_context() and (headers := g.get("storage_headers")) is not None:
            return headers
        return self._service_headers

    @property
    def session(self):
        if has_request_context() and (session := g.get("storage_session")) is not None:
            return session
        return self._service_session

    def set_headers(self, headers):
        if not has_request_context():
            raise RuntimeError(
                "The headers of a caller can only be set while handling a request"
            )
        # A new session per request: the headers of this caller must not be
        # visible to, or replaced by, any other request running at the same time
        session = requests.Session()
        session.headers.update(headers)
        g.storage_headers = dict(headers)
        g.storage_session = session

    def __calculate_md5(self, file):
        hash_obj = hashlib.md5()
        while chunk := file.read(parse_size("8 KiB")):
            hash_obj.update(chunk)
        file.seek(0)
        return hash_obj.hexdigest()

    def __convert_filesize(self, filesize_bytes):
        # NOTE: This function currently divides by 1024 for each step in the
        # conversion. According to the internet that's how windows calculates
        # it, but that does seem to be a mismatch on linux. For example, a file
        # that shows as 2.0 mb on linux is calculated as being 1.99 MB
        si_sufffixes = {
            0: "B",
            1: "KB",
            2: "MB",
            3: "GB",
            4: "TB",
            5: "PB",
        }
        counter = 0

        while 1 << 10 < filesize_bytes and counter < 5:
            filesize_bytes = filesize_bytes / (1 << 10)
            counter += 1
        return f"{round(filesize_bytes, 2)} {si_sufffixes[counter]}"

    def __get_filesize(self, file):
        original_file_position = file.tell()
        try:
            file.seek(0, os.SEEK_END)
            filesize_bytes = file.tell()
            return filesize_bytes

        except (io.UnsupportedOperation, AttributeError):
            return None
        finally:
            file.seek(original_file_position)

    def __get_filesize_s3(self, key, bucket):
        try:
            file_headers = self.s3.Bucket(bucket).meta.client.head_object(
                Bucket=bucket, Key=key
            )
            if filesize_bytes := file_headers.get("ContentLength"):
                return filesize_bytes
            return None
        except:
            return None

    def __get_exif_for_mediafile(self, mediafile):
        artist = f"source: {self.__get_item_metadata_value(mediafile, 'source')}"
        if photographer := self.__get_item_metadata_value(mediafile, "photographer"):
            artist = f"photographer: {photographer}, {artist}"
        rights = f"license: {self.__get_item_metadata_value(mediafile, 'rights')}"
        if copyrights := self.__get_item_metadata_value(mediafile, "copyright"):
            rights = f"rightsholder: {copyrights}, {rights}"
        return artist, rights

    def __get_file_content(self, file, mimetype):
        file_content = None
        if mimetype == "text/plain":
            file.seek(0)
            raw_data = file.read()
            file.seek(0)
            try:
                file_content = (
                    raw_data.decode("utf-8")
                    if isinstance(raw_data, bytes)
                    else raw_data
                )
            except UnicodeDecodeError as ex:
                # no filename in the message: it is user-controlled and may be
                # rendered as HTML by clients
                raise InvalidTextEncodingException(
                    "File is not valid UTF-8 text"
                ) from ex
        return file_content

    def __refine_media_mimetype(self, file, current_mime):
        """
        Looks inside the media container to determine if it's strictly audio or video.
        """
        try:
            file.seek(0)
            media_info = MediaInfo.parse(file)
            track_types = [track.track_type for track in media_info.tracks]

            if "Audio" in track_types and "Video" not in track_types:
                return "audio/mp4"
            elif "Video" in track_types:
                return current_mime

        except Exception:  # noqa: BLE001
            return current_mime
        finally:
            file.seek(0)

        return current_mime

    def __get_file_mimetype(self, file, key):
        file.seek(0)
        sample = file.read(parse_size("8 KiB"))
        file.seek(0)
        mime = magic.Magic(mime=True).from_buffer(sample)
        if mime == "application/octet-stream":
            mime = get_mimetype_from_filename(key)
        # libmagic only guesses the kind of text from keywords at the start of
        # a line (e.g. "union", ".de"), so for text the extension decides. This
        # also applies when libmagic misreads clean UTF-8 text as a binary
        # format (e.g. HP-GL for text starting with "SP"). Never applied to
        # content with NUL/control characters, or to compressed extensions.
        ext_mime, ext_encoding = _MIMETYPES.guess_type(key.split("/")[-1], strict=False)
        ext_is_text = (
            bool(ext_mime) and ext_mime.startswith("text/") and ext_encoding is None
        )
        if ext_is_text and (
            str(mime).startswith("text/") or _looks_like_utf8_text(sample)
        ):
            mime = ext_mime
        ambiguous_media_mimes = [
            "video/quicktime",
            "video/mp4",
            "audio/mp4",
            "video/3gpp",
        ]
        if mime in ambiguous_media_mimes or str(mime).startswith("video/"):
            mime = self.__refine_media_mimetype(file, mime)

        self.__validate_mimetype_access_control(mime)
        return mime

    def __get_item_metadata_value(self, item, key):
        for entry in item["metadata"]:
            if entry["key"] == key:
                return entry["value"]
        return False

    def __get_raw_id(self, item):
        return item.get("_key", item["_id"])

    def __get_scope(self, key, ticket=None):
        return (ticket["location"] if ticket else key).rpartition("/")[0]

    def __handle_duplicate_file(self, mediafile, mimetype, md5sum, filename, message):
        try:
            found_mediafile = self._get_mediafile(md5sum)
        except NotFoundException as nerr:
            self.__update_mediafile_information(mediafile, md5sum, filename, mimetype)
            app.logger.info(
                f"{message} No existing mediafile for file found, not deleting new one."
            )
            raise DuplicateFileException(
                f"{get_error_code(ErrorCode.DUPLICATE_FILE, get_alert())} {message.removeprefix(get_error_code(ErrorCode.DUPLICATE_FILE, get_write())).strip()}"
            ) from nerr
        mediafile_id = self.__get_raw_id(mediafile)
        is_merged = False
        if self.__get_raw_id(found_mediafile) != mediafile_id:
            if NEW_STORAGE_ENABLED:
                is_merged = self.__merge_duplicate(found_mediafile, mediafile_id)
            if is_merged:
                app.logger.info(
                    f"{message} Existing mediafile for file found, merged new one into it."
                )
            else:
                self.session.delete(
                    f"{self.collection_api_url}/mediafiles/{mediafile_id}"
                )
                app.logger.info(
                    f"{message} Existing mediafile for file found, deleting new one."
                )
        if self.is_metadata_updated(found_mediafile, mediafile):
            # NOTE: So this currently means the last seen filename is used.
            app.logger.info(f"{message} Metadata not up-to-date, updating.")
            payload = {
                "metadata": mediafile.get("metadata", []),
                "schema": {"type": "elody"},
                "type": "mediafile",
            }
            response = self.__send_with_conflict_retry(
                "PATCH",
                f"{self.collection_api_url}/mediafiles/{md5sum}",
                json=payload,
            )
            if not response.ok:
                app.logger.error(
                    f"Updating metadata of existing mediafile {md5sum} failed with {response.status_code}: {response.text[:500]}"
                )
        if (
            NEW_STORAGE_ENABLED
            and not is_merged
            and self.are_relations_updated(found_mediafile, mediafile)
        ):
            app.logger.info(f"{message} Relations not up-to-date, updating.")
            relations_payload = self.get_relations_payload(found_mediafile, mediafile)
            response = self.__send_with_conflict_retry(
                "PUT",
                f"{self.collection_api_url}/mediafiles/{md5sum}/relations",
                json=relations_payload,
            )
            if not response.ok:
                app.logger.error(
                    f"Updating relations of existing mediafile {md5sum} failed with {response.status_code}: {response.text[:500]}"
                )
        raise DuplicateFileException(
            f"{get_error_code(ErrorCode.DUPLICATE_FILE, get_alert())} {message.removeprefix(get_error_code(ErrorCode.DUPLICATE_FILE, get_write())).strip()}"
        )

    def __merge_duplicate(self, found_mediafile, duplicate_id):
        """Let the collection-api merge the duplicate into the existing mediafile.

        The collection-api knows how the client links mediafiles to entities, so
        it re-links everything that references the duplicate and deletes it.
        Returns False when the collection-api does not have the endpoint yet, so
        the caller can fall back to the legacy flow.
        """
        found_mediafile_id = self.__get_raw_id(found_mediafile)
        response = self.__send_with_conflict_retry(
            "POST",
            f"{self.collection_api_url}/mediafiles/{found_mediafile_id}/duplicates",
            json={"duplicate_id": duplicate_id},
        )
        if response.status_code == 405 or (
            response.status_code == 404
            and get_error_code(ErrorCode.ITEM_NOT_FOUND, get_read())
            not in response.text
        ):
            app.logger.warning(
                f"Collection-api has no duplicates endpoint, falling back to legacy duplicate handling for mediafile {duplicate_id}."
            )
            return False
        if not response.ok:
            app.logger.error(
                f"Merging duplicate {duplicate_id} into mediafile {found_mediafile_id} failed with {response.status_code}: {response.text[:500]}"
            )
            response.raise_for_status()
        return True

    def __validate_mimetype_access_control(self, mimetype):
        has_access_control = False
        if self.access_control_type == "allow":
            has_access_control = mimetype in self.access_control_list
        elif self.access_control_type == "deny":
            has_access_control = mimetype not in self.access_control_list
        if not has_access_control:
            raise ForbiddenMimetypeException(
                f"File mimetype {mimetype} is not allowed."
            )

    def __send_with_conflict_retry(self, method, url, **kwargs):
        """Send a request to the collection-api, retrying on optimistic concurrency conflicts.

        Only a 409 whose body reports an optimistic concurrency failure is retried;
        other 409s (duplicate derivative, uniqueness) are semantic and returned
        as-is. Returns the last response without raising, so every caller keeps
        its own error handling.
        """
        response = None
        for attempt in range(1, CONFLICT_RETRY_ATTEMPTS + 1):
            response = self.session.request(method, url, **kwargs)
            if (
                response.status_code != 409
                or OPTIMISTIC_CONCURRENCY_MESSAGE not in response.text
                or attempt == CONFLICT_RETRY_ATTEMPTS
            ):
                return response
            app.logger.warning(
                f"Concurrency conflict on {method} {url}, retrying (attempt {attempt}/{CONFLICT_RETRY_ATTEMPTS})"
            )
            self.__wait_before_conflict_retry(attempt)
        return response

    def __wait_before_conflict_retry(self, attempt):
        # The jitter grows with the delay, so writers that conflicted together
        # spread out instead of retrying in step
        delay = CONFLICT_RETRY_DELAYS[attempt - 1]
        sleep(delay + random.uniform(0, delay))

    def __signal_file_uploaded(
        self,
        mediafile,
        mimetype,
        url,
        headers,
        ticket=None,
        parent_job_id=None,
    ):
        low_priority = check_low_prio()
        attributes = {"type": "dams.file_uploaded", "source": "storage-api"}
        data = {
            "mediafile": mediafile,
            "mimetype": mimetype,
            "url": url,
            "headers": headers,
            "ticket": ticket,
            "parent_job_id": parent_job_id,
        }
        cleaned_mimetype_routing = mimetype.split(";")[0].strip().replace("/", ".")
        event = to_dict(CloudEvent(attributes, data))
        get_rabbit().send(
            event,
            routing_key=f"{ROUTING_KEY_PREFIX}.file_uploaded.{cleaned_mimetype_routing}",
            priority=1 if low_priority else 4,
        )

    def __update_mediafile_information(
        self,
        mediafile,
        md5sum,
        new_key,
        mimetype,
        exif_data=None,
        *,
        file_content=None,
    ):
        scope = self.__get_scope(new_key)
        new_key = new_key.split("/")[-1]
        mediafile_id = self.__get_raw_id(mediafile)
        version = mediafile.pop("_etag", None)
        changes = {
            "md5sum": md5sum,
            "original_filename": mediafile["filename"],
            "filename": new_key,
            "original_file_location": f"/download/{new_key}",
            "thumbnail_file_location": f"/iiif/3/{new_key}/full/,150/0/default.jpg",
            "mimetype": mimetype,
            "stub": False,
        }
        # set on the mediafile by upload_file before this method is called
        for field in ("file_creation_date", "filesize"):
            if field in mediafile:
                changes[field] = mediafile[field]
        if exif_data:
            changes["technical_metadata"] = exif_data

        def apply_changes(document):
            if not scope and md5sum not in document["identifiers"]:
                document["identifiers"].append(md5sum)
            document.update(changes)
            if not document.get(
                "technical_origin",
            ):  # It will otherwise overwrite the original if already present
                document["technical_origin"] = "original"
            return document

        url = f"{self.collection_api_url}/mediafiles/{mediafile_id}"
        app.logger.info(f"Trying to update mediafile information with url: {url}")
        if not version:
            app.logger.warning(
                f"No document version known for mediafile {mediafile_id}, updating without If-Match"
            )
        # The full PUT replaces the whole document. If-Match makes collection-api
        # reject it when the mediafile changed since we read it, instead of
        # silently overwriting those changes. On a conflict, re-read the
        # mediafile and apply our changes on top of the fresh version.
        document = mediafile
        for attempt in range(1, CONFLICT_RETRY_ATTEMPTS + 1):
            resp = self.session.put(
                url,
                json=apply_changes(document),
                headers={"If-Match": version} if version else {},
            )
            is_conflict = resp.status_code == 412 or (
                resp.status_code == 409 and OPTIMISTIC_CONCURRENCY_MESSAGE in resp.text
            )
            if not is_conflict or attempt == CONFLICT_RETRY_ATTEMPTS:
                break
            app.logger.warning(
                f"Concurrency conflict on PUT {url}, re-reading mediafile and retrying (attempt {attempt}/{CONFLICT_RETRY_ATTEMPTS})"
            )
            self.__wait_before_conflict_retry(attempt)
            document = self._get_mediafile(mediafile_id, include_etag=True)
            version = document.pop("_etag", None)
        if resp.status_code == 409 and not is_conflict and md5sum in resp.text:
            raise DuplicateFileException(
                f"{get_error_code(ErrorCode.DUPLICATE_FILE, get_write())}  | existing_file:{new_key} - Duplicate file {mediafile['original_filename']} matches existing file {new_key}.",
                new_key,
                md5sum,
            )
        resp.raise_for_status()
        if (
            file_content
            and mimetype == "text/plain"
            and (
                parent_mediafile_ids := [
                    relation["key"]
                    for relation in mediafile.get("relations", [])
                    if relation["type"] == "isOcrFor"
                ]
            )
        ):
            response = self.__send_with_conflict_retry(
                "PATCH",
                f"{self.collection_api_url}/mediafiles/{parent_mediafile_ids[0]}",
                json={
                    "metadata": [{"key": "text_from_ocr", "value": file_content}],
                    "schema": {"type": "elody"},
                    "type": "mediafile",
                },
            )
            if not response.ok:
                app.logger.error(
                    f"Storing text_from_ocr on mediafile {parent_mediafile_ids[0]} failed with {response.status_code}: {response.text[:500]}"
                )

    def _get_mediafile(self, mediafile_id, fatal=True, *, include_etag=False):
        req = self.session.get(f"{self.collection_api_url}/mediafiles/{mediafile_id}")
        if req.status_code == 200:
            mediafile = req.json()
            if include_etag:
                # opt-in: the version is stored under "_etag" and must be popped
                # again before the document is sent anywhere
                version = mediafile.get("document_version")
                version = (
                    _parse_etag(req.headers.get("ETag"))
                    if version in (None, "")
                    else str(version)
                )
                if version:
                    mediafile["_etag"] = version
            return mediafile
        elif not fatal:
            return None
        elif req.status_code == 404:
            raise NotFoundException(
                f"{get_error_code(ErrorCode.MEDIAFILE_NOT_FOUND, get_write())} Could not get mediafile with provided id '{mediafile_id}'"
            )
        else:
            app.logger.error(
                f"Received weird response from collection-api:\nstatus_code: {req.status_code}\nresponse content: {req.json()}"
            )
            raise NotFoundException(
                f"{get_error_code(ErrorCode.MEDIAFILE_NOT_FOUND, get_write())} Something went wrong while getting mediafile "
            )

    def add_exif_data(self, mediafile):
        if "image" not in mediafile["mimetype"]:
            return
        image = self.download_file(mediafile["filename"])["stream"]
        img = Image.open(image)
        exif = img.getexif()
        exif[0x013B], exif[0x8298] = self.__get_exif_for_mediafile(mediafile)
        buf = io.BytesIO()
        img.save(buf, img.format, exif=exif)
        buf.seek(0)
        self.s3.Bucket(self.__get_bucket_name()).upload_fileobj(
            Fileobj=buf, Key=self.__get_key(mediafile["filename"])
        )
        response = self.__send_with_conflict_retry(
            "PATCH",
            f"{self.collection_api_url}/mediafiles/{mediafile['identifiers'][0]}",
            json={"exif": str(exif), "schema": {"type": "elody"}, "type": "mediafile"},
        )
        if not response.ok:
            app.logger.error(
                f"Storing exif on mediafile {mediafile['identifiers'][0]} failed with {response.status_code}: {response.text[:500]}"
            )

    def check_file_exists(self, filename, md5sum, ticket=None, bucket_name=None):
        if self.duplicate_file_check in ["True", True, "true"]:
            bucket_name = bucket_name or self.__get_bucket_name(ticket)
            client = self.s3.Bucket(bucket_name).meta.client
            scope = self.__get_scope(filename, ticket)
            prefix = f"{scope}/{md5sum}" if scope else md5sum
            objects = client.list_objects_v2(Bucket=bucket_name, Prefix=prefix)
            if len(objects.get("Contents", [])):
                existing_file = objects.get("Contents", [])[0]["Key"]
                error_message = f" | existing_file:{existing_file} - Duplicate file {filename} matches existing file {existing_file}."
                existing_metadata = client.head_object(
                    Bucket=bucket_name, Key=existing_file
                ).get("Metadata", {})
                if mediafile_id := existing_metadata.get("mediafile-id"):
                    error_message += f" existing_mediafile:{mediafile_id}"
                raise DuplicateFileException(
                    f"{get_error_code(ErrorCode.DUPLICATE_FILE, get_write())} {error_message}",
                    existing_file,
                    md5sum,
                )

    def check_health(self):
        self.s3.buckets.all()
        return True

    def delete_files(self, files):
        payload = {"Objects": [{"Key": file} for file in files], "Quiet": True}
        self.s3.Bucket(self.__get_bucket_name()).delete_objects(Delete=payload)

    def download_file(self, file_name, range=None, ticket=None):
        bucket_name = self.__get_bucket_name(ticket)
        client = self.s3.Bucket(bucket_name).meta.client
        try:
            if range:
                file_obj = client.get_object(
                    Bucket=bucket_name,
                    Key=self.__get_key(file_name, ticket=ticket),
                    Range=range,
                )
            else:
                file_obj = client.get_object(
                    Bucket=bucket_name, Key=self.__get_key(file_name, ticket=ticket)
                )
        except ClientError as cerr:
            message = f"File {file_name} not found with key {self.__get_key(file_name, ticket=ticket)}"
            app.logger.error(message)
            raise FileNotFoundException(
                f"{get_error_code(ErrorCode.FILE_NOT_FOUND, get_write())} {message}"
            ) from cerr
        return {"stream": file_obj["Body"], "content_length": file_obj["ContentLength"]}

    def get_file_info(self, file_name, ticket=None):
        content_type = get_mimetype_from_filename(file_name)
        if ticket:
            bucket_name = self.__get_bucket_name(ticket)
            client = self.s3.Bucket(bucket_name).meta.client
            file_info = client.head_object(
                Bucket=bucket_name, Key=self.__get_key(file_name, ticket=ticket)
            )
            file_info["ContentType"] = content_type
            return file_info
        return {"ContentType": content_type}

    def get_stream_generator(self, stream):
        return stream.iter_chunks()

    def is_metadata_updated(self, old_mediafile, new_mediafile):
        old_metadata = [
            f"{metadata['key']}:{metadata['value']}"
            for metadata in old_mediafile.get("metadata", [])
        ]
        new_metadata = [
            f"{metadata['key']}:{metadata['value']}"
            for metadata in new_mediafile.get("metadata", [])
        ]
        return bool(set(new_metadata) - set(old_metadata))

    # TODO: remove once all clients run a collection-api with /mediafiles/<id>/duplicates  # noqa: FIX002
    def are_relations_updated(self, old_mediafile, new_mediafile):
        old_relations = [
            f"{relation['key']}:{relation['type']}"
            for relation in old_mediafile.get("relations", [])
        ]
        new_relations = [
            f"{relation['key']}:{relation['type']}"
            for relation in new_mediafile.get("relations", [])
        ]
        return bool(set(new_relations) - set(old_relations))

    # TODO: remove once all clients run a collection-api with /mediafiles/<id>/duplicates  # noqa: FIX002
    def get_relations_payload(self, old_mediafile, new_mediafile):
        old_relations = old_mediafile.get("relations", [])
        new_relations = new_mediafile.get("relations", [])
        for item in old_relations:
            new_relations = [
                relation
                for relation in new_relations
                if relation["key"] != item["key"] or relation["type"] != item["type"]
            ]

        return new_relations + old_relations

    def __get_bucket_name(self, ticket=None):
        if ticket:
            return ticket["bucket"]
        if bucket := os.getenv("MINIO_BUCKET"):
            return bucket
        raise MissingBucketnameException(
            f"{get_error_code(ErrorCode.NO_BUCKET_SPECIFIED, get_write())} No bucket for upload was specified"
        )

    def __get_key(
        self,
        key,
        md5sum=None,
        ticket=None,
        technical_origin: TechnicalOrigins = TechnicalOrigins.ORIGINAL,
    ):
        input_key = ticket["location"] if ticket else key
        split_key = input_key.split("/")
        match technical_origin:
            case TechnicalOrigins.TRANSCODE:
                split_key[-1] = f"{TechnicalOrigins.TRANSCODE.value}-{split_key[-1]}"
            case TechnicalOrigins.THUMBNAIL:
                split_key[-1] = f"{TechnicalOrigins.THUMBNAIL.value}-{split_key[-1]}"
            case _:
                pass

        if md5sum:
            split_key[-1] = f"{md5sum}-{split_key[-1]}"
        return "/".join(split_key)

    def _get_exif_data(self, file):
        image = Image.open(file)
        exif_data = image.getexif()._get_merged_dict()
        file.seek(0)
        data = []
        if exif_data is None:
            return None
        for key, value in exif_data.items():
            if key in ExifTags.TAGS:
                value = self._handle_value_to_be_serializable(value)
                data.append({"key": ExifTags.TAGS[key], "value": value})
        return data

    def _handle_value_to_be_serializable(self, value):
        if isinstance(value, TiffImagePlugin.IFDRational):
            return str(value)
        elif isinstance(value, bytes):
            return "(Binary data suppressed)"
        elif isinstance(value, (tuple, list)):
            return [self._handle_value_to_be_serializable(v) for v in value]
        elif isinstance(value, dict):
            return {
                k: self._handle_value_to_be_serializable(v) for k, v in value.items()
            }
        else:
            return value

    def _check_keys_and_extract_creation_dates(self, exif_data):
        keys_to_check = [
            "DateTimeOriginal",
            "DateTimeDigitized",
            "exif_datetime",
            "Xmp.xmp.CreateDate",
            "Xmp.xmp.MetadataDate",
            "Xmp.dc.date",
        ]
        values_by_key = {item["key"]: item["value"] for item in exif_data}
        for key in keys_to_check:
            date_str = values_by_key.get(key)
            if not date_str:
                continue
            try:
                # exif writes dates as "2025:07:28 15:38:50", which dateutil reads as
                # a time only, silently dating the mediafile today
                return (
                    datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
                    .astimezone()
                    .isoformat()
                )
            except ValueError:
                pass
            try:
                return parser.parse(date_str).isoformat()
            except (ValueError, OverflowError):
                # ponytail: an unparsable date is dropped so the field stays a single
                # type and remains sortable
                continue
        return None

    def upload_file(
        self,
        file,
        mediafile_id,
        key,
        ticket,
        parent_job_id=None,
        *,
        md5sum=None,
        skip_s3_upload=False,
        bucket_name=None,
        is_duplicate=False,
    ):
        mediafile = self._get_mediafile(mediafile_id, include_etag=True)

        md5sum = md5sum or self.__calculate_md5(file)
        mimetype = self.__get_file_mimetype(file, key)
        if md5sum == "d41d8cd98f00b204e9800998ecf8427e":
            if (
                key.split(".")[-1] == "txt"
            ):  # cannot detect based on mimetype, since mimetype of all emtpy files is "aplication/x-empty"
                raise EmptyFileException(
                    f"{get_error_code(ErrorCode.EMPTY_FILE, get_alert())} | filename:{key} - Mediafile with filename {key} is empty",
                    key,
                )
            raise EmptyFileException("Empty file, upload aborted")
        file_content = self.__get_file_content(file, mimetype)
        exif_data = self._get_exif_data(file) if mimetype.startswith("image") else []
        mediafile["file_creation_date"] = self._check_keys_and_extract_creation_dates(
            exif_data
        )
        try:
            if skip_s3_upload:
                if is_duplicate:
                    self.check_file_exists(key, md5sum, ticket)
            else:
                self.check_file_exists(key, md5sum, ticket)
        except DuplicateFileException as ex:
            if mediafile and self.__get_scope(key, ticket):
                if not mediafile.get("md5sum"):
                    self.session.delete(
                        f"{self.collection_api_url}/mediafiles/{self.__get_raw_id(mediafile)}"
                    )
                raise
            if mediafile:
                self.__handle_duplicate_file(
                    mediafile, mimetype, ex.md5sum, ex.filename, ex.message
                )
        if not skip_s3_upload:
            key = self.__get_key(key, md5sum=md5sum, ticket=ticket)
            self.s3.Bucket(self.__get_bucket_name(ticket)).upload_fileobj(
                Fileobj=file,
                Key=key,
                ExtraArgs={"Metadata": {"mediafile-id": mediafile_id}},
            )
        if mediafile:
            bucket = bucket_name or ticket.get("bucket")
            mediafile["filesize"] = self.__get_filesize_s3(
                key, bucket
            ) or self.__get_filesize(file)
            try:
                self.__update_mediafile_information(
                    mediafile,
                    md5sum,
                    key,
                    mimetype,
                    exif_data,
                    file_content=file_content,
                )
            except DuplicateFileException as ex:
                # Known in the database, but its file was missing from storage
                self.__handle_duplicate_file(
                    mediafile, mimetype, ex.md5sum, ex.filename, ex.message
                )
            mediafile = self._get_mediafile(mediafile_id)
            download_url = urlparse(mediafile["original_file_location"])
            self.__signal_file_uploaded(
                mediafile,
                mimetype,
                f"{re.sub(r'/storage/v1/?$', '', self.storage_api_url)}{download_url.path}?{download_url.query}",
                self.headers,
                ticket,
                parent_job_id,
            )

    def __resolve_existing_derivative(self, md5sum, mediafile_id, technical_origin):
        existing = self._get_mediafile(md5sum, fatal=False)
        if not existing:
            raise DerivativeConflictException(
                f"Could not find the existing document for identifier {md5sum}"
            )
        if existing.get("technical_origin") != technical_origin:
            raise DerivativeConflictException(
                f"Identifier {md5sum} is already used by a document that is not a {technical_origin} derivative"
            )
        relation_type = os.getenv(
            "DERIVATIVE_RELATION_TYPE_TEMPLATE", "isTECHNICAL_ORIGINFor"
        ).replace("TECHNICAL_ORIGIN", technical_origin.title())
        if not any(
            relation.get("key") == mediafile_id
            and relation.get("type") == relation_type
            for relation in existing.get("relations") or []
        ):
            response = self.__send_with_conflict_retry(
                "POST",
                f"{self.collection_api_url}/mediafiles/{md5sum}/relations",
                json=[{"key": mediafile_id, "type": relation_type}],
            )
            if not response.ok:
                app.logger.error(
                    f"Adding {relation_type} relation to {mediafile_id} on existing {technical_origin} {md5sum} failed with {response.status_code}: {response.text[:500]}"
                )
                response.raise_for_status()
            app.logger.info(
                f"Added {relation_type} relation to {mediafile_id} on existing {technical_origin} {md5sum}"
            )
        return existing.get("filename")

    def upload_transcode(
        self,
        file,
        mediafile_id,
        key,
        ticket,
        ignore_duplicate_check: bool = False,
    ):
        md5sum = self.__calculate_md5(file)
        if md5sum == "d41d8cd98f00b204e9800998ecf8427e":
            raise EmptyFileException("Empty file, upload aborted")
        key = self.__get_key(
            key,
            md5sum=md5sum,
            technical_origin=TechnicalOrigins.TRANSCODE,
            ticket=ticket,
        )
        mimetype = self.__get_file_mimetype(file, key)
        try:
            self.check_file_exists(key, md5sum)
            self.s3.Bucket(self.__get_bucket_name(ticket)).upload_fileobj(
                Fileobj=file, Key=key
            )
        except DuplicateFileException as ex:
            # The key contains the md5 and the technical origin, so the file in
            # S3 is our own derivative from an earlier, partially failed attempt.
            # Continue so the derivative document and display_filename get
            # completed instead of failing on every retry.
            is_own_derivative = ex.filename == key
            if not is_own_derivative and (
                not ignore_duplicate_check or not NEW_STORAGE_ENABLED
            ):
                raise

        new_key = key.split("/")[-1]
        original_filename = self.__get_filename_from_key(key)

        data = {
            "filename": key,
            "md5sum": md5sum,
            "transcode_file_location": f"/download/{new_key}",
            "thumbnail_file_location": f"/iiif/3/{new_key}/full/,150/0/default.jpg",
            "original_filename": original_filename,
            "technical_origin": "transcode",
            "mimetype": mimetype,
        }
        bucket = self.__get_bucket_name(ticket)
        data["filesize"] = self.__get_filesize_s3(key, bucket) or self.__get_filesize(
            file
        )
        display_filename = key
        try:
            self.__send_with_conflict_retry(
                "POST",
                f"{self.collection_api_url}/mediafiles/{mediafile_id}/derivatives",
                json=data,
            ).raise_for_status()
        except requests.HTTPError as ex:
            if ex.response is None or ex.response.status_code != 409:
                raise Exception(str(ex)) from ex  # noqa: TRY002
            app.logger.warning(
                f"Creating transcode {md5sum} for mediafile {mediafile_id} returned 409: {ex.response.text[:500]}"
            )
            display_filename = self.__resolve_existing_derivative(
                md5sum, mediafile_id, "transcode"
            )
            app.logger.info(
                f"Transcode {md5sum} already exists for mediafile {mediafile_id}, only updating display_filename"
            )
        except Exception as ex:
            raise Exception(str(ex)) from ex  # noqa: TRY002
        try:
            self.__send_with_conflict_retry(
                "PATCH",
                f"{self.collection_api_url}/mediafiles/{mediafile_id}",
                json={
                    "display_filename": display_filename,
                    "schema": {"type": "elody"},
                    "type": "mediafile",
                },
            ).raise_for_status()
        except Exception as ex:
            raise Exception(str(ex)) from ex  # noqa: TRY002

    def upload_thumbnail(
        self,
        file,
        mediafile_id,
        key,
        ticket,
        ignore_duplicate_check: bool = False,
    ):
        md5sum = self.__calculate_md5(file)
        if md5sum == "d41d8cd98f00b204e9800998ecf8427e":
            raise EmptyFileException("Empty file, upload aborted")
        key = self.__get_key(
            key,
            md5sum=md5sum,
            technical_origin=TechnicalOrigins.THUMBNAIL,
            ticket=ticket,
        )
        mimetype = self.__get_file_mimetype(file, key)
        try:
            self.check_file_exists(key, md5sum)
            self.s3.Bucket(self.__get_bucket_name(ticket)).upload_fileobj(
                Fileobj=file, Key=key
            )
        except DuplicateFileException as ex:
            # The key contains the md5 and the technical origin, so the file in
            # S3 is our own derivative from an earlier, partially failed attempt.
            # Continue so the derivative document and thumbnail_filename get
            # completed instead of failing on every retry.
            is_own_derivative = ex.filename == key
            if not is_own_derivative and (
                not ignore_duplicate_check or not NEW_STORAGE_ENABLED
            ):
                raise

        new_key = key.split("/")[-1]
        original_filename = self.__get_filename_from_key(key)

        data = {
            "filename": key,
            "md5sum": md5sum,
            "transcode_file_location": f"/download/{new_key}",
            "thumbnail_file_location": f"/iiif/3/{new_key}/full/,150/0/default.jpg",
            "original_filename": original_filename,
            "technical_origin": "thumbnail",
            "mimetype": mimetype,
        }
        bucket = self.__get_bucket_name(ticket)
        data["filesize"] = self.__get_filesize_s3(key, bucket) or self.__get_filesize(
            file
        )
        thumbnail_key = key
        try:
            self.__send_with_conflict_retry(
                "POST",
                f"{self.collection_api_url}/mediafiles/{mediafile_id}/derivatives",
                json=data,
            ).raise_for_status()
        except requests.HTTPError as ex:
            if ex.response is None or ex.response.status_code != 409:
                raise Exception(str(ex)) from ex  # noqa: TRY002
            app.logger.warning(
                f"Creating thumbnail {md5sum} for mediafile {mediafile_id} returned 409: {ex.response.text[:500]}"
            )
            thumbnail_key = self.__resolve_existing_derivative(
                md5sum, mediafile_id, "thumbnail"
            )
            app.logger.info(
                f"Thumbnail {md5sum} already exists for mediafile {mediafile_id}, only updating thumbnail_filename"
            )
        except Exception as ex:
            raise Exception(str(ex)) from ex  # noqa: TRY002
        try:
            self.__send_with_conflict_retry(
                "PATCH",
                f"{self.collection_api_url}/mediafiles/{mediafile_id}",
                json={
                    "thumbnail_filename": thumbnail_key,
                    "thumbnail_file_location": f"/iiif/3/{thumbnail_key.split('/')[-1]}/full/,150/0/default.jpg",
                    "schema": {"type": "elody"},
                    "type": "mediafile",
                },
            ).raise_for_status()
        except Exception as ex:
            raise Exception(str(ex)) from ex  # noqa: TRY002

    def __get_filename_from_key(self, key):
        uuid_pattern = re.compile(r"[0-9a-fA-F]{32}-")
        original_filename = uuid_pattern.sub("", key)
        return original_filename
