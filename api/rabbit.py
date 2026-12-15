import json
import pika

from config.settings import RABBITMQ_URL, RAG_INGEST_QUEUE


def get_connection() -> pika.BlockingConnection:
    params = pika.URLParameters(RABBITMQ_URL)
    return pika.BlockingConnection(params)


def declare_ingest_queue(channel) -> None:
    channel.queue_declare(queue=RAG_INGEST_QUEUE, durable=True)


def publish_ingest_job(payload: dict) -> None:
    conn = get_connection()
    try:
        channel = conn.channel()
        declare_ingest_queue(channel)
        channel.basic_publish(
            exchange="",
            routing_key=RAG_INGEST_QUEUE,
            body=json.dumps(payload).encode("utf-8"),
            properties=pika.BasicProperties(
                delivery_mode=pika.DeliveryMode.Persistent,
                content_type="application/json",
            ),
        )
    finally:
        conn.close()
        
# --- Notes ---
# json / pika: Serialize the job dict and talk to RabbitMQ.
# config.settings: Pulls RABBITMQ_URL and RAG_INGEST_QUEUE without hardcoding.
# get_connection: Parses the broker URL and opens a synchronous connection.
# declare_ingest_queue: Ensures the queue exists with durable=True across restarts.
# publish_ingest_job: Opens a channel, publishes JSON bytes with Persistent delivery, and always closes the connection in finally.
#---- End Notes ----