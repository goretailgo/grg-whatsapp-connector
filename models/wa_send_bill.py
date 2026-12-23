"""Send a POS bill on WhatsApp by receipt number + phone (used by /whatsapp/api/send-bill).

Every attempt is a grg.wa.log row (mode "api"). The rate limits count those rows together with
the POS sends, because WhatsApp judges the phone number, not where the message came from.
"""
import base64
import logging
import re
from datetime import timedelta

import requests

from odoo import api, fields, models
from odoo.exceptions import UserError

from .res_company import PARAM_KEY, PARAM_URL

_logger = logging.getLogger(__name__)

NOT_ON_WA = "is not on WhatsApp"
# Log rows that reached WhatsApp: messages, number lookups and failed API sends.
# Bills POS tried to send while WhatsApp was disconnected do not use up the limit.
REACHED_WA = ["|", "|", ("state", "in", ("sent", "sending")), ("error", "like", NOT_ON_WA),
              "&", ("mode", "=", "api"), ("state", "=", "failed")]
KHATRI_REPORT = "khatri_pos_discount.action_report_khatri_receipt_pdf"
IMAGE_CSS = "html{zoom:2.4} body{margin:0;padding:10px;background:#fff;width:300px}"
DAY = 86400
DUPLICATE_SECS = 600
# Defaults; each one can be changed in System Parameters as grg_whatsapp_connector.<key>
LIMITS = {
    "api_gap_seconds": 5,           # seconds between two messages from one WhatsApp number
    "api_per_minute": 6,            # messages per WhatsApp number
    "api_per_hour": 60,
    "api_per_day": 250,
    "api_customer_per_day": 5,      # messages to one customer
    "api_receipt_per_day": 3,       # same receipt to the same customer
    "api_calls_per_minute": 30,     # calls per API user, wrong receipt numbers included
}


class GrgWaApiError(Exception):
    def __init__(self, status, code, message, retry_after=0):
        super().__init__(message)
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after


class GrgWaLog(models.Model):
    _inherit = "grg.wa.log"

    mode = fields.Selection(selection_add=[("api", "API")], ondelete={"api": "cascade"})
    state = fields.Selection(
        selection_add=[("sending", "Sending"), ("rejected", "Rejected")],
        ondelete={"sending": "cascade", "rejected": "cascade"},
    )

    @api.model
    def _grg_api_limit(self, key):
        raw = self.env["ir.config_parameter"].sudo().get_param(f"grg_whatsapp_connector.{key}") or ""
        return int(raw) if raw.strip().isdigit() and int(raw) > 0 else LIMITS[key]

    @api.model
    def _grg_api_check(self, domain, secs, limit, what):
        """Raise 429 if `limit` rows matching `domain` already exist in the last `secs` seconds."""
        now = fields.Datetime.now()
        row = self.search(
            [*domain, ("create_date", ">", now - timedelta(seconds=secs))],
            order="create_date desc, id desc", offset=limit - 1, limit=1,
        )
        if row:
            wait = max(1, int((row.create_date + timedelta(seconds=secs) - now).total_seconds()) + 1)
            raise GrgWaApiError(429, "RATE_LIMITED", f"{what}. Try again in {wait} seconds.", wait)

    @api.model
    def _grg_api_reserve(self, vals):
        """Check the limits and book a slot in one short, committed transaction.

        The table lock is the first statement, so parallel calls queue here and each one counts
        the slots booked before it. It does not block POS sends.
        Returns (log id, False), or (log id, True) if this bill was already sent just now.
        """
        with self.env.registry.cursor() as cr:
            cr.execute("LOCK TABLE grg_wa_log IN SHARE UPDATE EXCLUSIVE MODE")
            Log = self.env(cr=cr)["grg.wa.log"].sudo()
            now = fields.Datetime.now()
            to_customer = [("number", "=", vals["number"]), *REACHED_WA]
            same_bill = [*to_customer, ("pos_order_id", "=", vals["pos_order_id"])]

            recent = Log.search(
                [*same_bill, ("state", "in", ("sent", "sending")),
                 ("create_date", ">", now - timedelta(seconds=DUPLICATE_SECS))], limit=1)
            if recent.state == "sent":
                return recent.id, True
            if recent:
                raise GrgWaApiError(409, "SEND_IN_PROGRESS", "This bill is already being sent to this number.", 30)

            last = Log.search([*to_customer, ("create_date", ">", now - timedelta(seconds=DAY))], limit=1)
            if NOT_ON_WA in (last.error or ""):
                raise GrgWaApiError(422, "NOT_ON_WHATSAPP", f"+{vals['number']} {NOT_ON_WA}.")

            get = Log._grg_api_limit
            Log._grg_api_check(same_bill, DAY, get("api_receipt_per_day"), "Daily limit reached for this receipt")
            Log._grg_api_check(to_customer, DAY, get("api_customer_per_day"), "Daily limit reached for this customer")
            shop = [("company_id", "=", vals["company_id"]), *REACHED_WA]
            Log._grg_api_check(shop, get("api_gap_seconds"), 1, "Another message was sent just now")
            Log._grg_api_check(shop, 60, get("api_per_minute"), "WhatsApp limit per minute reached")
            Log._grg_api_check(shop, 3600, get("api_per_hour"), "WhatsApp limit per hour reached")
            Log._grg_api_check(shop, DAY, get("api_per_day"), "WhatsApp limit per day reached")
            return Log.create({**vals, "state": "sending"}).id, False


class PosOrder(models.Model):
    _inherit = "pos.order"

    @api.model
    def _grg_wa_api_send_bill(self, receipt_no, phone):
        """Runs as the API user. Raises GrgWaApiError on every refusal."""
        receipt_no, phone = str(receipt_no or "").strip()[:64], str(phone or "").strip()[:32]
        if not receipt_no or not phone:
            raise GrgWaApiError(400, "MISSING_PARAM", "receipt_no and phone are required.")
        Log = self.env["grg.wa.log"].sudo()
        Log._grg_api_check(
            [("mode", "=", "api"), ("user_id", "=", self.env.uid)],
            60, Log._grg_api_limit("api_calls_per_minute"), "Too many API calls")
        vals = {
            "reference": receipt_no, "doc_type": "receipt", "mode": "api", "number": phone,
            "user_id": self.env.uid, "company_id": self.env.company.id,
        }
        try:
            order, number = self._grg_wa_api_validate(receipt_no, phone)
            vals.update(reference=order.pos_reference or order.name, number=number, pos_order_id=order.id,
                        partner_id=order.partner_id.id, company_id=order.company_id.id)
            session = self._grg_wa_api_session(order.company_id)
        except GrgWaApiError as e:
            Log._grg_log_detached({**vals, "state": "rejected", "error": e.message})
            raise

        result = {"receipt_no": vals["reference"], "order_id": order.id, "sent_to": f"+{number}"}
        log_id, already_sent = Log._grg_api_reserve(vals)
        if already_sent:
            return {**result, "already_sent": True}

        done = {"state": "failed"}
        try:
            path, payload, image = order._grg_wa_api_document()
            symbol = order.currency_id.symbol
            caption = (
                f"Hi {order.partner_id.name}," if order.partner_id else "Hi,"
            ) + (
                f"\nThank you for shopping at {order.company_id.name}.\n"
                f"Receipt: {vals['reference']}\nAmount: {symbol} {order.amount_total:,.2f}"
            )
            done.update(caption=caption, image=image)
            status, data = self._grg_wa_api_call(
                "POST", f"/sessions/{session}/{path}", {**payload, "number": number, "caption": caption})
            error = data.get("error") or f"HTTP {status}"
            if status == 409:
                done["state"] = "rejected"
                raise GrgWaApiError(503, "WHATSAPP_NOT_CONNECTED", error, 60)
            if status == 404 and NOT_ON_WA in error:
                raise GrgWaApiError(422, "NOT_ON_WHATSAPP", f"+{number} {NOT_ON_WA}.")
            if status >= 400:
                raise GrgWaApiError(502, "SEND_FAILED", error)
            done["state"] = "sent"
        except GrgWaApiError as e:
            done["error"] = e.message
            if e.code == "SEND_UNCONFIRMED":
                done["state"] = "sending"  # may have been delivered: keep blocking a repeat
            raise
        except Exception as e:
            done["error"] = str(e)
            raise
        finally:
            self._grg_wa_api_store("grg.wa.log", log_id, done)
        self._grg_wa_api_store("pos.order", order.id, {"grg_wa_receipt_sent": True})
        return {**result, "already_sent": False, "message_id": data.get("id")}

    @api.model
    def _grg_wa_api_validate(self, receipt_no, phone):
        try:
            number = self.env.company._grg_wa_normalize_number(phone)
        except UserError as e:
            raise GrgWaApiError(400, "INVALID_PHONE", str(e.args[0])) from None
        # no sudo: the API user only finds bills of their own companies
        order = self.search(["|", ("pos_reference", "=", receipt_no), ("name", "=", receipt_no)], limit=2)
        if not order:
            raise GrgWaApiError(404, "RECEIPT_NOT_FOUND", f"Receipt {receipt_no} not found.")
        if len(order) > 1:
            raise GrgWaApiError(409, "RECEIPT_NOT_UNIQUE", f"More than one bill has receipt number {receipt_no}.")
        if order.state in ("draft", "cancel"):
            raise GrgWaApiError(409, "RECEIPT_NOT_PAID", f"Receipt {receipt_no} is not paid.")
        order = order.sudo()
        return order.with_company(order.company_id).with_context(tz=self.env.user.tz or "Asia/Kolkata"), number

    @api.model
    def _grg_wa_api_session(self, company):
        session = company.sudo().grg_wa_session
        if session:
            status, data = self._grg_wa_api_call("GET", f"/sessions/{session}/status", timeout=10)
            if status >= 400:
                raise GrgWaApiError(502, "SEND_FAILED", data.get("error") or f"HTTP {status}")
            if data.get("state") == "open":
                return session
        raise GrgWaApiError(
            503, "WHATSAPP_NOT_CONNECTED",
            f"WhatsApp is not connected for {company.name}. Scan the QR in Settings > Companies > WhatsApp.", 60)

    @api.model
    def _grg_wa_api_call(self, method, path, payload=None, timeout=60):
        ICP = self.env["ir.config_parameter"].sudo()
        base = (ICP.get_param(PARAM_URL) or "http://127.0.0.1:3100").rstrip("/")
        try:
            resp = requests.request(method, base + path, json=payload, timeout=timeout,
                                    headers={"x-api-key": ICP.get_param(PARAM_KEY) or ""})
        except requests.RequestException as e:
            _logger.warning("WhatsApp helper: %s", e)
            if method == "GET":
                raise GrgWaApiError(503, "SERVICE_DOWN", "WhatsApp helper service is not reachable.", 60) from None
            raise GrgWaApiError(504, "SEND_UNCONFIRMED", "WhatsApp did not confirm in time. The bill may still "
                                "arrive, so check the phone before resending.") from None
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, {}

    def _grg_wa_api_document(self):
        """Bill as (helper route, payload, image to keep in the log)."""
        self.ensure_one()
        Report = self.env["ir.actions.report"]
        # 1. the image POS already made for this bill: identical to the printed receipt
        log = self.env["grg.wa.log"].search([("pos_order_id", "=", self.id), ("image", "!=", False)], limit=1)
        image = log.with_context(bin_size=False).image
        # 2. the khatri_pos_discount receipt, drawn on the server
        khatri = self.env.ref(KHATRI_REPORT, raise_if_not_found=False)
        if not image and khatri:
            html = Report._render_qweb_html(KHATRI_REPORT, self.ids)[0].decode()
            html = re.sub(r"<script\b.*?</script>|<link\b[^>]*>", "", html, flags=re.S)
            html = html.replace("</head>", f"<style>{IMAGE_CSS}</style></head>", 1)
            try:
                jpg = Report._run_wkhtmltoimage([html], 768, 0, image_format="jpg")[0]
            except (UserError, OSError):
                jpg = None
            image = base64.b64encode(jpg) if jpg else False
        if image:
            image = image.decode() if isinstance(image, bytes) else image
            return "send-image", {"base64": image, "mimetype": "image/jpeg"}, image
        # 3. PDF: khatri receipt, else the invoice
        if khatri:
            pdf = Report._render_qweb_pdf(KHATRI_REPORT, self.ids)[0]
        elif self.account_move.state == "posted":
            pdf = Report._render_qweb_pdf("account.account_invoices", self.account_move.ids)[0]
        else:
            raise GrgWaApiError(
                422, "BILL_NOT_AVAILABLE",
                "No bill to send: it was never sent from POS, has no invoice, and khatri_pos_discount is not installed.")
        name = re.sub(r"[^\w.-]+", "_", self.pos_reference or self.name)
        return "send-document", {"base64": base64.b64encode(pdf).decode(), "fileName": f"{name}.pdf",
                                 "mimetype": "application/pdf"}, False

    @api.model
    def _grg_wa_api_store(self, model, res_id, vals):
        """Own transaction: the message is already out, so a rollback here must not undo or repeat it."""
        try:
            with self.env.registry.cursor() as cr:
                self.env(cr=cr)[model].sudo().browse(res_id).write(vals)
        except Exception:
            _logger.exception("Could not update %s %s after WhatsApp send", model, res_id)
