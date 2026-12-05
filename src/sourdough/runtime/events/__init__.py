"""Port 5 EventTransport implementations (SQL default, NATS JetStream optional)."""

from sourdough.foundation.topics import topic_matches, validate_topic, validate_topic_filter
from sourdough.runtime.events.nats import NatsJetStreamTransport
from sourdough.runtime.events.registry import create_event_transport
from sourdough.runtime.events.sql import SqlEventTransport

__all__ = [
    "NatsJetStreamTransport",
    "SqlEventTransport",
    "create_event_transport",
    "topic_matches",
    "validate_topic",
    "validate_topic_filter",
]
