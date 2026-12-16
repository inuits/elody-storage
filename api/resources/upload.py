from app import policy_factory
from constants_storage import TechnicalOrigins
from flask import request
from inuits_policy_based_auth import RequestContext
from resources.base_resource import BaseResource, client_error_message


class Upload(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        parent_job_id = request.args.get("parent_job_id")
        user = self.get_user_from_request_and_ticket(request)
        return self._handle_file_upload(
            parent_job_id=parent_job_id,
            user=user,
        )


class UploadWithTicket(BaseResource):
    def post(self):
        try:
            ticket = self._get_ticket(request.args.get("ticket_id"))
            parent_job_id = request.args.get("parent_job_id")
            user = self.get_user_from_request_and_ticket(request, ticket)
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 400

        return self._handle_file_upload(
            ticket=ticket,
            parent_job_id=parent_job_id,
            user=user,
        )


class UploadKey(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self, key):
        parent_job_id = request.args.get("parent_job_id")
        user = self.get_user_from_request_and_ticket(request)
        return self._handle_file_upload(key=key, parent_job_id=parent_job_id, user=user)


class UploadKeyWithTicket(BaseResource):
    def post(self, key):
        try:
            ticket = self._get_ticket(request.args.get("ticket_id"))
            parent_job_id = request.args.get("parent_job_id")
            user = self.get_user_from_request_and_ticket(request, ticket)
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 400

        return self._handle_file_upload(
            key=key,
            ticket=ticket,
            parent_job_id=parent_job_id,
            user=user,
        )


class UploadTranscode(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            ticket_id = request.args.get("ticket_id")
            parent_job_id = request.args.get("parent_job_id")
            ignore_duplicate_check = (
                request.args.get("ignore_duplicate_check", "false").lower() == "true"
            )
            user = self.get_user_from_request_and_ticket(request)
            if ticket_id:
                ticket = self._get_ticket(ticket_id)
                return self._handle_file_upload(
                    technical_origin=TechnicalOrigins.TRANSCODE,
                    ticket=ticket,
                    parent_job_id=parent_job_id,
                    user=user,
                    ignore_duplicate_check=ignore_duplicate_check,
                )
            else:
                return self._handle_file_upload(
                    technical_origin=TechnicalOrigins.TRANSCODE,
                    parent_job_id=parent_job_id,
                    user=user,
                    ignore_duplicate_check=ignore_duplicate_check,
                )
        except Exception as ex:  # noqa: BLE001
            return client_error_message(ex), 400


class UploadThumbnail(BaseResource):
    @policy_factory.authenticate(RequestContext(request))
    def post(self):
        try:
            ticket_id = request.args.get("ticket_id")
            parent_job_id = request.args.get("parent_job_id")
            ignore_duplicate_check = (
                request.args.get("ignore_duplicate_check", "false").lower() == "true"
            )
            user = self.get_user_from_request_and_ticket(request)
            if ticket_id:
                ticket = self._get_ticket(ticket_id)
                return self._handle_file_upload(
                    technical_origin=TechnicalOrigins.THUMBNAIL,
                    ticket=ticket,
                    parent_job_id=parent_job_id,
                    user=user,
                    ignore_duplicate_check=ignore_duplicate_check,
                )
            else:
                return self._handle_file_upload(
                    technical_origin=TechnicalOrigins.THUMBNAIL,
                    parent_job_id=parent_job_id,
                    user=user,
                    ignore_duplicate_check=ignore_duplicate_check,
                )
        except Exception as e:  # noqa: BLE001
            return client_error_message(e), 400
