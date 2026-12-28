from app import policy_factory
from elody.exceptions import (
    DuplicateFileException,
    EmptyFileException,
    NotFoundException,
)
from flask import request
from inuits_policy_based_auth import RequestContext
from os import getenv
from resources.base_resource import BaseResource, client_error_message
from storage_exceptions import (
    ForbiddenMimetypeException,
    InvalidTextEncodingException,
)
from werkzeug.exceptions import BadRequest


def get_stream_ticket(resource, ticket_id, mediafile_id, allow_expired):
    if not ticket_id:
        return None
    ticket = resource._get_ticket(ticket_id, allow_expired=allow_expired)
    if not ticket.get("location", "").rpartition("/")[0]:
        return None
    if ticket.get("mediafile_id") != mediafile_id:
        raise BadRequest("The ticket does not belong to this mediafile")
    if ticket.get("bucket") != getenv("MINIO_BUCKET"):
        raise BadRequest("The ticket does not belong to the upload bucket")
    return ticket


class InitStream(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            if not (mediafile_id := request.args.get("mediafile_id")):
                raise BadRequest("Missing required query parameter 'mediafile_id'")
            ticket_id = request.args.get("ticket_id")
            get_stream_ticket(self, ticket_id, mediafile_id, allow_expired=False)
            stream_id = self.store.init_stream(key=mediafile_id)
            return {
                "stream_id": stream_id,
                "mediafile_id": mediafile_id,
                **({"ticket_id": ticket_id} if ticket_id else {}),
            }, 200
        except BadRequest as ex:
            return str(ex), 400
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 500


class SignChunk(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            request_body = request.get_json()
            upload_url = self.store.sign_chunk(
                stream_id=request_body["stream_id"],
                key=request_body["mediafile_id"],
                chunk_sequence=int(request_body["chunk_sequence"]),
            )
            return {"upload_url": upload_url}, 200
        except BadRequest as ex:
            return str(ex), 400
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 500


class StreamStatus(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def get(self):
        try:
            if not (stream_id := request.args.get("stream_id")):
                raise BadRequest("Missing required query parameter 'stream_id'")
            if not (mediafile_id := request.args.get("mediafile_id")):
                raise BadRequest("Missing required query parameter 'mediafile_id'")
            uploaded_chunks = self.store.get_stream_status(
                stream_id=stream_id, key=mediafile_id
            )
            return {"uploaded_chunks": uploaded_chunks}, 200
        except BadRequest as ex:
            return str(ex), 400
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 500


class CompleteStream(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            request_body = request.get_json()
            ticket = get_stream_ticket(
                self,
                request_body.get("ticket_id"),
                request_body["mediafile_id"],
                allow_expired=True,
            )
            self.store.complete_stream(
                stream_id=request_body["stream_id"],
                key=request_body["mediafile_id"],
                chunks_info=request_body["chunks_info"],
                file_info=request_body["file_info"],
                legacy_store=self.storage,
                ticket=ticket,
            )
            return {}, 200
        except EmptyFileException as ex:
            return ex.message, 422
        except DuplicateFileException as ex:
            return str(ex), 409
        except ForbiddenMimetypeException as ex:
            return str(ex), 415
        except InvalidTextEncodingException as ex:
            return str(ex), 422
        except NotFoundException as ex:
            return str(ex), 404
        except KeyError as ex:
            return f"Missing field {ex}", 400
        except BadRequest as ex:
            return str(ex), 400
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 500


class AbortStream(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            request_body = request.get_json()
            self.store.abort_stream(
                stream_id=request_body["stream_id"], key=request_body["mediafile_id"]
            )
            return {}, 204
        except BadRequest as e:
            return str(e), 400
        except Exception as e:  # noqa: BLE001
            return client_error_message(e), 500
