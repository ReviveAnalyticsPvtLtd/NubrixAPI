"""
Posts one Slack message an hour while Gemini calls fail because the prepaid credits ran out.

Google has no low-balance alert or balance API for prepaid credits, so the first failed call is the
earliest signal. Every model from `utils.llm.getGenaiLlm` carries `creditsAlertHandler`.
"""

from langchain_core.callbacks import BaseCallbackHandler

from utils.logger import logger
from utils.slackAlert import postSlackAlert

ALERT_NAME = "geminiCreditsDepleted"
ALERT_INTERVAL_SECONDS = 3600
_DEPLETED_TEXT = "prepayment credits are depleted"
_MESSAGE = (
    ":rotating_light: Gemini prepaid credits are depleted, so every AI feature in Nubrix is failing. "
    "Top up the balance in Google AI Studio. This alert repeats at most once an hour while calls keep failing."
)


def isCreditsDepleted(error: BaseException) -> bool:
    # The wrapper's message repeats the SDK error, but check the cause too in case that changes.
    for _ in range(3):
        if error is None:
            return False
        if _DEPLETED_TEXT in str(error).lower():
            return True
        error = error.__cause__
    return False


class _CreditsAlertHandler(BaseCallbackHandler):
    def on_llm_error(self, error: BaseException, **kwargs) -> None:
        if isCreditsDepleted(error):
            logger.error("credits_alert: Gemini prepaid credits are depleted")
            postSlackAlert(ALERT_NAME, _MESSAGE, ALERT_INTERVAL_SECONDS)


creditsAlertHandler = _CreditsAlertHandler()
