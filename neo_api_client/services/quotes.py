import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from json import JSONDecodeError

from neo_api_client.logger import get_logger
from neo_api_client.rest import rate_limit_headers

logger = get_logger(__name__)

# A JavaScript ``Date.prototype.toString()`` rendering, which the quotes
# backend sometimes sends for ``lstup_time`` instead of the documented
# epoch-seconds string, e.g.
#   "Fri Oct 30 2026 05:30:00 GMT+0530 (India Standard Time)"
#   "Mon Jan 01 1900 05:21:10 GMT+0521 (India Standard Time)"
# Month names are matched explicitly (not via strptime's %b) so parsing does
# not depend on the process locale.
_JS_DATE_RE = re.compile(
    r"^\s*[A-Za-z]{3}\s+(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+(?P<year>\d{4})\s+"
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\s+GMT(?P<sign>[+-])(?P<oh>\d{2})(?P<om>\d{2})"
)
_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}


def _normalize_lstup_time(value):
    """Return ``lstup_time`` as the documented epoch-seconds string.

    - Epoch seconds (int or numeric string) pass through as a string.
    - A JavaScript ``Date.toString()`` string is converted to epoch seconds.
    - The exchange's "blank" placeholder for a never-updated instrument
      (1900-01-01, i.e. a negative epoch value) becomes ``"0"``, matching how
      the market-data WebSocket feed reports the same case.
    - Anything unrecognised (including ``None``) is returned unchanged.
    """
    if value is None or isinstance(value, bool):
        return value

    epoch = None
    if isinstance(value, (int, float)):
        epoch = int(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+(\.\d+)?", stripped):
            epoch = int(float(stripped))
        else:
            match = _JS_DATE_RE.match(stripped)
            month = _MONTHS.get(match.group("mon").lower()) if match else None
            if match and month:
                try:
                    offset = timedelta(hours=int(match.group("oh")), minutes=int(match.group("om")))
                    if match.group("sign") == "-":
                        offset = -offset
                    dt = datetime(
                        int(match.group("year")),
                        month,
                        int(match.group("day")),
                        int(match.group("h")),
                        int(match.group("m")),
                        int(match.group("s")),
                        tzinfo=timezone(offset),
                    )
                    epoch = int(dt.timestamp())
                except ValueError:
                    epoch = None

    if epoch is None:
        logger.warning("quotes_lstup_time_unrecognized", lstup_time=value)
        return value
    return str(max(epoch, 0))


def _normalize_quote(q):
    if isinstance(q, dict) and "lstup_time" in q:
        return {**q, "lstup_time": _normalize_lstup_time(q["lstup_time"])}
    return q


def _normalize_quotes(body):
    """Return a quotes response body with per-quote fields normalized.

    Builds new containers rather than mutating ``body``, so the raw backend
    response already handed to the logger is left exactly as received.
    """
    if isinstance(body, list):
        return [_normalize_quote(q) for q in body]
    if isinstance(body, dict) and isinstance(body.get("data"), list):
        return {**body, "data": [_normalize_quote(q) for q in body["data"]]}
    return body


class QuotesAPI:
    def __init__(self, api_client):
        self.api_client = api_client
        self.rest_client = api_client.rest_client

    def get_quotes(self, instrument_tokens=None, quote_type=None):
        if not quote_type:
            quote_type = "all"

        neo_symbol_str = ",".join(
            f"{item['exchange_segment']}|{item['instrument_token']}" for item in instrument_tokens
        )

        # The REST API expects the "|" and "," delimiters between multiple
        # exchange_segment|instrument_token pairs to stay literal in the path
        # segment (e.g. .../neosymbol/nse_cm|1333,nse_cm|19084/all); only
        # encode any other characters.
        encoded_neo_symbol_str = urllib.parse.quote(neo_symbol_str, safe="|,")

        header_params = {
            "Authorization": self.api_client.configuration.consumer_key,
            "Content-Type": "application/x-www-form-urlencoded",
        }

        URL = self.api_client.configuration.get_url_details("quotes_neo_symbol")
        URL = URL.format(
            neo_symbols=encoded_neo_symbol_str,
            quote_type=quote_type,
        )

        quotes = self.rest_client.request(
            url=URL,
            method="GET",
            headers=header_params,
        )

        try:
            body = quotes.json()
            limit_headers = rate_limit_headers(quotes)
            if limit_headers and isinstance(body, dict):
                body["rateLimit"] = limit_headers

            # The shared REST client's own request/response log (INFO level)
            # size-caps large bodies to a truncated preview, which can hide
            # per-quote fields (e.g. lstup_time) in a multi-instrument batch.
            # Log them explicitly here instead, uncapped: a compact per-quote
            # summary at INFO (small enough to never need truncating), and
            # the full raw response at DEBUG for deeper investigation (e.g.
            # diagnosing an unexpected lstup_time value from the backend).
            quotes_list = body if isinstance(body, list) else None
            if quotes_list is not None:
                logger.info(
                    "quotes_received",
                    count=len(quotes_list),
                    quotes=[
                        {
                            "exchange_token": q.get("exchange_token"),
                            "display_symbol": q.get("display_symbol"),
                            "exchange": q.get("exchange"),
                            "ltp": q.get("ltp"),
                            "lstup_time": q.get("lstup_time"),
                        }
                        for q in quotes_list
                        if isinstance(q, dict)
                    ],
                )
            logger.debug("quotes_response_raw", response=body)

            # Logged above as received from the backend (so an odd value can
            # still be diagnosed); returned to the caller normalized.
            return _normalize_quotes(body)

        except JSONDecodeError as e:
            return {
                "Error": "Unexpected response format",
                "Exception": str(e),
                "StatusCode": getattr(quotes, "status_code", None),
                "ContentType": quotes.headers.get("Content-Type"),
                "ResponseText": quotes.text[:5000],
                "RequestURL": URL,
            }
