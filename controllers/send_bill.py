import json
import logging

from odoo import http
from odoo.http import request

from ..models.wa_send_bill import GrgWaApiError

_logger = logging.getLogger(__name__)


class GrgWaApi(http.Controller):

    # POST /whatsapp/api/send-bill   {"receipt_no": "2614-9-000036", "phone": "9876543210"}
    # Header: Authorization: Bearer <ODOO_API_KEY>  (user needs Point of Sale rights)
    @http.route("/whatsapp/api/send-bill", type="http", auth="bearer", methods=["POST"], csrf=False)
    def send_bill(self, **params):
        try:
            if not request.env.user.has_group("point_of_sale.group_pos_user"):
                raise GrgWaApiError(403, "FORBIDDEN", "This API user has no Point of Sale rights.")
            if request.httprequest.mimetype == "application/json":
                try:
                    params = json.loads(request.httprequest.get_data() or b"{}")
                except ValueError:
                    params = None
                if not isinstance(params, dict):
                    raise GrgWaApiError(400, "BAD_JSON", "Body must be a JSON object.")
            result = request.env["pos.order"]._grg_wa_api_send_bill(params.get("receipt_no"), params.get("phone"))
            return self._reply({"ok": True, "result": result})
        except GrgWaApiError as e:
            body = {"ok": False, "code": e.code, "error": e.message}
            if e.retry_after:
                body["retry_after"] = e.retry_after
            return self._reply(body, e.status, e.retry_after)
        except Exception:
            _logger.exception("send-bill failed")
            return self._reply({"ok": False, "code": "SERVER_ERROR", "error": "Unexpected error, see the Odoo log."}, 500)

    def _reply(self, body, status=200, retry_after=0):
        headers = [("Content-Type", "application/json"), ("Cache-Control", "no-store")]
        if retry_after:
            headers.append(("Retry-After", str(retry_after)))
        return request.make_response(json.dumps(body), status=status, headers=headers)
