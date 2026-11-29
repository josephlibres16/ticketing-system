import logging

from app.classifier.base import Classifier
from app.classifier.keyword import KeywordClassifier
from app.classifier.llm import ClaudeClassifier, FallbackClassifier
from app.config import Settings


def get_classifier(settings: Settings) -> Classifier:
    """Keyword when CLASSIFIER_BACKEND=keyword or no API key, else Claude with keyword fallback."""
    api_key = settings.ANTHROPIC_API_KEY.get_secret_value().strip()
    if settings.CLASSIFIER_BACKEND.lower() != "llm" or not api_key:
        return KeywordClassifier()
    try:
        primary = ClaudeClassifier(
            api_key=api_key, model=settings.CLASSIFIER_MODEL, effort=settings.CLASSIFIER_EFFORT
        )
    except Exception as exc:  # SDK missing or client construction failed: intake must still work
        logging.getLogger(__name__).warning(
            "Claude classifier unavailable (%s); using keyword classifier", type(exc).__name__
        )
        return KeywordClassifier()
    return FallbackClassifier(primary, KeywordClassifier())
