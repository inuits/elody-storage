from contextlib import closing
from io import BytesIO
from os import getenv
from typing import TYPE_CHECKING

from boto3 import client, resource
from botocore.config import Config
from elody.error_codes import ErrorCode, get_error_code, get_write
from elody.exceptions import DuplicateFileException, EmptyFileException
from storage_exceptions import (
    ForbiddenMimetypeException,
    InvalidTextEncodingException,
    MissingBucketnameException,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_s3.service_resource import S3ServiceResource


class StreamedS3Store:
    def __init__(self):
        self._config = Config(
            signature_version="s3v4", retries={"max_attempts": 10, "mode": "standard"}
        )
        self.resource: S3ServiceResource = resource(
            "s3",
            endpoint_url=getenv("MINIO_ENDPOINT"),
            aws_access_key_id=getenv("MINIO_ACCESS_KEY"),
            aws_secret_access_key=getenv("MINIO_SECRET_KEY"),
            config=self._config,
        )
        self.client: S3Client = self.resource.meta.client
        self.public_client: S3Client = client(
            "s3",
            endpoint_url=getenv("MINIO_ENDPOINT_EXT", "http://minio.localhost:8000"),
            aws_access_key_id=getenv("MINIO_ACCESS_KEY"),
            aws_secret_access_key=getenv("MINIO_SECRET_KEY"),
            config=self._config,
        )

    def init_stream(self, *, key: str):
        return self.client.create_multipart_upload(Bucket=self.__get_bucket(), Key=key)[
            "UploadId"
        ]

    def sign_chunk(self, *, stream_id: str, key: str, chunk_sequence: int):
        return self.public_client.generate_presigned_url(
            ClientMethod="upload_part",
            Params={
                "Bucket": self.__get_bucket(),
                "Key": key,
                "PartNumber": chunk_sequence,
                "UploadId": stream_id,
            },
            ExpiresIn=3600,
        )

    def get_stream_status(self, *, stream_id: str, key: str):
        response = self.client.list_parts(
            Bucket=self.__get_bucket(),
            Key=key,
            UploadId=stream_id,
        )
        return [
            {
                "sequence_number": part["PartNumber"],  # pyright: ignore
                "hash": part["ETag"],  # pyright: ignore
            }
            for part in response.get("Parts", [])
        ]

    def complete_stream(
        self,
        *,
        stream_id: str,
        key: str,
        chunks_info: list[dict],
        file_info: dict,
        legacy_store,
        ticket: dict | None = None,
    ):
        bucket_name = self.__get_bucket()
        filename = f"{file_info['md5sum']}-{file_info['name']}"
        if ticket and (scope := ticket["location"].rpartition("/")[0]):
            filename = f"{scope}/{filename}"

        try:
            legacy_store.check_file_exists(
                filename, file_info["md5sum"], bucket_name=bucket_name
            )
            is_duplicate = False
        except DuplicateFileException as exception:
            self.abort_stream(stream_id=stream_id, key=key)
            filename = (
                exception.filename
                or str(exception)
                .split("existing_file:")[-1]
                .split(" - Duplicate file")[0]
                .strip()
            )
            is_duplicate = True
        else:
            parts = [
                {
                    "ETag": chunk_info["hash"],
                    "PartNumber": int(chunk_info["sequence_number"]),
                }
                for chunk_info in chunks_info
            ]
            self.client.complete_multipart_upload(
                Bucket=bucket_name,
                Key=key,
                UploadId=stream_id,
                MultipartUpload={
                    "Parts": sorted(parts, key=lambda part: part["PartNumber"])  # pyright: ignore
                },
            )
            self.resource.Bucket(bucket_name).copy(
                {"Bucket": bucket_name, "Key": key}, filename
            )
            self.client.delete_object(Bucket=bucket_name, Key=key)

        response = self.client.get_object(Bucket=bucket_name, Key=filename)
        with response["Body"] as file_stream:
            header_data = file_stream.read(1 * (1024**3))
            with closing(BytesIO(header_data)) as file_part:
                file_part.name = file_info["name"]
                try:
                    legacy_store.upload_file(
                        file=file_part,
                        mediafile_id=key,
                        key=filename,
                        ticket=ticket,
                        parent_job_id=None,
                        md5sum=file_info["md5sum"],
                        skip_s3_upload=True,
                        bucket_name=bucket_name,
                        is_duplicate=is_duplicate,
                    )
                except (
                    EmptyFileException,
                    ForbiddenMimetypeException,
                    InvalidTextEncodingException,
                ):
                    # These are raised before the mediafile is updated, so the
                    # object we just copied is orphaned. Never delete it when it
                    # is a duplicate: filename then points to the existing file.
                    if not is_duplicate:
                        self.client.delete_object(Bucket=bucket_name, Key=filename)
                    raise

    def abort_stream(self, *, stream_id: str, key: str):
        try:
            self.client.abort_multipart_upload(
                Bucket=self.__get_bucket(), Key=key, UploadId=stream_id
            )
        except self.client.exceptions.NoSuchUpload:
            pass

    def __get_bucket(self):
        if bucket := getenv("MINIO_BUCKET"):
            return bucket
        raise MissingBucketnameException(
            f"{get_error_code(ErrorCode.NO_BUCKET_SPECIFIED, get_write())} No bucket for upload was specified"
        )
