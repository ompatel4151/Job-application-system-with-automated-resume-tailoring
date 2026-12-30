"""The Kafka side: topics, and a publish that waits for the broker's answer."""

import threading
import time
from functools import lru_cache

from app.config import settings

REQUESTED = "tailoring.requested"
COMPLETED = "tailoring.completed"
DEAD_LETTER = "tailoring.dlq"

PARTITIONS = 3
PUBLISH_TIMEOUT = 5.0


class PublishError(Exception):
    pass


@lru_cache(maxsize=1)
def _producer():
    from confluent_kafka import Producer

    return Producer({
        "bootstrap.servers": settings.kafka_bootstrap,
        "enable.idempotence": True,  # the client's own retries can't duplicate a message
        "linger.ms": 0,
        "message.timeout.ms": int(PUBLISH_TIMEOUT * 1000),
    })


def publish(topic: str, key: str | None, value: bytes) -> None:
    """Returns once the broker has the message, or raises PublishError."""
    producer, delivered, errors = _producer(), threading.Event(), []

    def on_delivery(error, _message):
        if error:
            errors.append(str(error))
        delivered.set()

    try:
        producer.produce(topic, value=value, key=key, on_delivery=on_delivery)
    except BufferError as exc:
        raise PublishError("the producer queue is full") from exc
    # Polling serves every thread's callbacks, so ours may run in another
    # request's poll; short polls keep that from costing us a full timeout.
    deadline = time.monotonic() + PUBLISH_TIMEOUT + 1
    while not delivered.is_set():
        if time.monotonic() > deadline:
            raise PublishError("the broker didn't answer")
        producer.poll(0.01)
    if errors:
        raise PublishError(errors[0])


def ensure_topics() -> None:
    from confluent_kafka import KafkaError, KafkaException
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient({"bootstrap.servers": settings.kafka_bootstrap})
    topics = [NewTopic(t, num_partitions=PARTITIONS, replication_factor=1)
              for t in (REQUESTED, COMPLETED, DEAD_LETTER)]
    for future in admin.create_topics(topics).values():
        try:
            future.result(timeout=10)
        except KafkaException as exc:
            if exc.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
                raise
