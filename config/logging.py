import logging
import re
from copy import deepcopy

from django.utils.log import DEFAULT_LOGGING

_ACCOUNT_LINK = re.compile(r"""(/account/(?:register|password/reset)/confirm/)[^\s"']+""")


class RedactAccountLinks(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _ACCOUNT_LINK.sub(r"\1[скрыто]", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


LOGGING = deepcopy(DEFAULT_LOGGING)
LOGGING["filters"]["redact_account_links"] = {"()": "config.logging.RedactAccountLinks"}
for handler in LOGGING["handlers"].values():
    handler.setdefault("filters", []).append("redact_account_links")
