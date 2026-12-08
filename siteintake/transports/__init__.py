"""Real CloudEvents binding transports for HTTP and AMQP channels."""

from siteintake.transports.amqp_channel import AmqpChannelRuntime, AmqpCloudProducer
from siteintake.transports.framing import read_frame, write_frame
from siteintake.transports.http_channel import HttpChannelRuntime, HttpCloudProducer
from siteintake.transports.producers import (
    ChannelMessageSpec,
    ChannelUnavailable,
    ReliableChannelSender,
)

__all__ = [
    "read_frame",
    "write_frame",
    "HttpChannelRuntime",
    "HttpCloudProducer",
    "AmqpChannelRuntime",
    "AmqpCloudProducer",
    "ChannelMessageSpec",
    "ReliableChannelSender",
    "ChannelUnavailable",
]
