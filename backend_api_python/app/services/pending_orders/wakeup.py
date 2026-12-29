"""Advisory Kafka wakeups after durable enqueue; polling covers lost notifications."""

import os
import threading
import time

from app.events.kafka import KafkaEventConsumer, KafkaEventProducer
from app.events.protocol import OrderIntentEventV1
from app.events.topics import topic_for_event
from app.utils.logger import get_logger

logger = get_logger(__name__)
_lock = threading.Lock()
_producer = None
_retry_after = 0.0


def enabled():
    raw = os.getenv("PENDING_ORDER_EVENTS_ENABLED")
    if raw is None or not str(raw).strip():
        raw = os.getenv("KAFKA_EVENT_PUBLISH_ENABLED", "true")
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def notify_order_enqueued(request, pending_id):
    global _producer, _retry_after
    if not enabled() or os.getenv("SKIP_STARTUP_HOOKS", "").lower() in {"1", "true"}:
        return
    try:
        with _lock:
            if time.monotonic() < _retry_after:
                return
            if _producer is None:
                _producer = KafkaEventProducer()
            _producer.publish(OrderIntentEventV1.create(
                exchange_id=request.exchange_id or "signal",
                credential_id=request.credential_id,
                account_type=request.market_type,
                strategy_id=request.strategy_id,
                intent={"pending_order_id": int(pending_id), "execution_mode": request.execution_mode},
                producer="strategy-order-gateway",
            ))
    except Exception:
        with _lock:
            _retry_after = time.monotonic() + 30
        logger.warning("Order wakeup unavailable; durable queue polling remains active", exc_info=True)


def consume_order_wakeups(stop, notify):
    if not enabled():
        return
    while not stop.is_set():
        consumer = None
        try:
            consumer = KafkaEventConsumer(
                topics=[topic_for_event(OrderIntentEventV1.event_type)],
                group_id="quantdinger-pending-order-wakeup-v1",
            )
            def handle(event):
                if event.event_type == OrderIntentEventV1.event_type:
                    notify()
                return True
            while not stop.is_set():
                consumer.poll_once(handle, timeout=0.5)
        except Exception:
            logger.warning("Order wakeup consumer disconnected; retaining polling", exc_info=True)
        finally:
            if consumer is not None:
                consumer.close()
        stop.wait(5)
