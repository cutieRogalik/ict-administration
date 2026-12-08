import os

from confluent_kafka.admin import (
    AdminClient,
    NewTopic,
    NewPartitions,
    ConfigResource,
    ConfigEntry,
    AlterConfigOpType,
    ResourceType,
)

broker = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
topic = os.getenv("KAFKA_TOPIC", "orders")
partitions = int(os.getenv("TOPIC_PARTITIONS", "1"))

config = {
    "cleanup.policy": "delete",
    "retention.ms": os.getenv("TOPIC_RETENTION_MS", "604800000"),
    "segment.ms": os.getenv("TOPIC_SEGMENT_MS", "60000"),
}

admin = AdminClient({
    "bootstrap.servers": broker
})

metadata = admin.list_topics(timeout=20)

if topic not in metadata.topics:
    print(f"Creating topic {topic}")

    new_topic = NewTopic(
        topic,
        num_partitions=partitions,
        replication_factor=1,
        config=config
    )

    admin.create_topics([new_topic])[topic].result()

else:
    current = len(metadata.topics[topic].partitions)

    print(f"Current partitions: {current}")
    print(f"Desired partitions: {partitions}")

    if partitions > current:
        admin.create_partitions([
            NewPartitions(topic, partitions)
        ])[topic].result()

        print("Partition count increased")

    elif partitions < current:
        print("Cannot decrease partition count without recreating topic")

    resource = ConfigResource(ResourceType.TOPIC, topic)

    for name, value in config.items():
        resource.add_incremental_config(
            ConfigEntry(
                name,
                value,
                incremental_operation=AlterConfigOpType.SET
            )
        )

    admin.incremental_alter_configs([resource])[resource].result()

print("Topic configuration applied successfully")
