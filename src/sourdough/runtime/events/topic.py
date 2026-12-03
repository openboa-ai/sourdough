"""Re-export shared pure topic matcher from foundation/topics.py (zero duplicated validation)."""

from sourdough.foundation.topics import topic_matches, validate_topic, validate_topic_filter

__all__ = ["topic_matches", "validate_topic", "validate_topic_filter"]
