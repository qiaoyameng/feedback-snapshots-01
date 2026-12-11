"""Sending and receiving messages."""

from __future__ import annotations

from itertools import count
from threading import local
from typing import TYPE_CHECKING

from .common import maybe_declare
from .compression import compress
from .connection import PooledConnection, is_connection, maybe_channel
from .entity import Exchange, Queue, maybe_delivery_mode
from .exceptions import ContentDisallowed
from .serialization import dumps, prepare_accept_content
from .utils.functional import ChannelPromise, maybe_list

if TYPE_CHECKING:
    from types import TracebackType

__all__ = ('Exchange', 'Queue', 'Producer', 'Consumer')

DEFAULT_BATCH_SIZE = 1000


class _ProducerBatchState:
    """State shared by nested batch contexts in one producer thread."""

    def __init__(self, max_size):
        self.max_size = max_size
        self.aborted = False
        self.session = None
        self.immediate = False

    def _get_session(self, channel):
        if self.immediate:
            return None
        if self.session is None:
            create_batch = getattr(channel, 'create_publish_batch', None)
            supports_batch = getattr(channel, 'supports_batch_publish', True)
            if create_batch is None or not supports_batch:
                self.immediate = True
                return None
            self.session = create_batch(max_size=self.max_size)
        elif self.session.channel is not channel:
            raise RuntimeError(
                'Producer channel changed while a publish batch was active',
            )
        return self.session

    def publish(self, channel, message, **kwargs):
        if self.aborted:
            raise RuntimeError('Cannot publish through an aborted batch')
        session = self._get_session(channel)
        if session is None:
            return channel.basic_publish(message, **kwargs)
        return session.publish(message, **kwargs)

    def flush(self):
        if self.aborted:
            raise RuntimeError('Cannot flush an aborted batch')
        if self.session is not None:
            self.session.flush()

    def abort(self):
        if self.aborted:
            return
        self.aborted = True
        if self.session is not None:
            self.session.discard()

    def close(self):
        if self.session is not None:
            self.session.close()


class _ProducerBatch:
    """Context manager returned by :meth:`Producer.batch`."""

    def __init__(self, producer, max_size):
        self.producer = producer
        self.max_size = max_size
        self.state = None
        self.is_outermost = False
        self.entered = False
        self.active = False

    def __enter__(self):
        if self.entered:
            raise RuntimeError('Publish batch context cannot be re-entered')
        self.entered = True
        self.active = True

        state = getattr(self.producer._batch_local, 'current', None)
        if state is None:
            state = _ProducerBatchState(self.max_size)
            self.producer._batch_local.current = state
            self.is_outermost = True
        self.state = state
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        state = self.state
        if state is None:
            return None

        cleanup_error = None
        try:
            if self.is_outermost:
                del self.producer._batch_local.current

            if exc_type is not None:
                try:
                    state.abort()
                except BaseException as exc:
                    cleanup_error = exc

            if self.is_outermost:
                if exc_type is None and not state.aborted:
                    try:
                        state.flush()
                    except BaseException as exc:
                        cleanup_error = exc
                try:
                    state.close()
                except BaseException as exc:
                    if cleanup_error is None:
                        cleanup_error = exc
        finally:
            self.active = False

        if exc_type is None and cleanup_error is not None:
            raise cleanup_error
        return None

    def flush(self):
        """Flush messages buffered by the active batch."""
        if not self.active:
            raise RuntimeError('Publish batch context is not active')
        self.state.flush()


class Producer:
    """Message Producer.

    Arguments:
    ---------
        channel (kombu.Connection, ChannelT): Connection or channel.
        exchange (kombu.entity.Exchange, str): Optional default exchange.
        routing_key (str): Optional default routing key.
        serializer (str): Default serializer. Default is `"json"`.
        compression (str): Default compression method.
            Default is no compression.
        auto_declare (bool): Automatically declare the default exchange
            at instantiation. Default is :const:`True`.
        on_return (Callable): Callback to call for undeliverable messages,
            when the `mandatory` or `immediate` arguments to
            :meth:`publish` is used. This callback needs the following
            signature: `(exception, exchange, routing_key, message)`.
            Note that the producer needs to drain events to use this feature.
    """

    #: Default exchange
    exchange = None

    #: Default routing key.
    routing_key = ''

    #: Default serializer to use. Default is JSON.
    serializer = None

    #: Default compression method.  Disabled by default.
    compression = None

    #: By default, if a default exchange is set,
    #: that exchange will be declare when publishing a message.
    auto_declare = True

    #: Basic return callback.
    on_return = None

    #: Set if channel argument was a Connection instance (using
    #: default_channel).
    __connection__ = None

    def __init__(self, channel, exchange=None, routing_key=None,
                 serializer=None, auto_declare=None, compression=None,
                 on_return=None):
        self._channel = channel
        self.exchange = exchange
        self.routing_key = routing_key or self.routing_key
        self.serializer = serializer or self.serializer
        self.compression = compression or self.compression
        self.on_return = on_return or self.on_return
        self._channel_promise = None
        self._batch_local = local()
        if self.exchange is None:
            self.exchange = Exchange('')
        if auto_declare is not None:
            self.auto_declare = auto_declare

        if self._channel:
            self.revive(self._channel)

    def __repr__(self):
        return f'<Producer: {self._channel}>'

    def __reduce__(self):
        return self.__class__, self.__reduce_args__()

    def __reduce_args__(self):
        return (None, self.exchange, self.routing_key, self.serializer,
                self.auto_declare, self.compression)

    def declare(self):
        """Declare the exchange.

        Note:
        ----
            This happens automatically at instantiation when
            the :attr:`auto_declare` flag is enabled.
        """
        if self.exchange.name:
            self.exchange.declare()

    def maybe_declare(self, entity, retry=False, **retry_policy):
        """Declare exchange if not already declared during this session."""
        if entity:
            if retry:
                connection = self.connection
                on_revive = retry_policy.get('on_revive')

                def revive(channel):
                    if channel.connection.client is connection:
                        self.revive(channel)
                    if on_revive:
                        on_revive(channel)

                retry_policy['on_revive'] = revive
            return maybe_declare(entity, self.channel, retry, **retry_policy)

    @property
    def supports_batch_publish(self):
        """Return whether the active transport can defer batched publishes."""
        connection = self.connection
        if connection is None:
            return False
        try:
            transport_support = connection.transport.implements.batch_publish
        except AttributeError:
            return False
        channel = self._channel
        if channel is not None and not isinstance(channel, ChannelPromise):
            configured_support = getattr(
                channel,
                'supports_batch_publish',
                transport_support,
            )
        else:
            configured_support = getattr(
                connection.transport,
                'supports_batch_publish',
                transport_support,
            )
        return bool(transport_support and configured_support)

    def batch(self, max_size=DEFAULT_BATCH_SIZE):
        """Group normal :meth:`publish` calls into transport-owned batches.

        Unsupported transports retain immediate publication.  A successful
        outermost context exit flushes pending messages; an exceptional exit
        discards messages that have not already been flushed.

        :param max_size: Maximum transport operations to buffer before an
            automatic flush. Must be a positive integer.
        :type max_size: int
        """
        if (isinstance(max_size, bool) or
                not isinstance(max_size, int) or max_size <= 0):
            raise ValueError('max_size must be a positive integer')
        return _ProducerBatch(self, max_size)

    def _delivery_details(self, exchange, delivery_mode=None,
                          maybe_delivery_mode=maybe_delivery_mode,
                          Exchange=Exchange):
        if isinstance(exchange, Exchange):
            return exchange.name, maybe_delivery_mode(
                delivery_mode or exchange.delivery_mode,
            )
        # exchange is string, so inherit the delivery
        # mode of our default exchange.
        return exchange, maybe_delivery_mode(
            delivery_mode or self.exchange.delivery_mode,
        )

    def publish(self, body, routing_key=None, delivery_mode=None,
                mandatory=False, immediate=False, priority=0,
                content_type=None, content_encoding=None, serializer=None,
                headers=None, compression=None, exchange=None, retry=False,
                retry_policy=None, declare=None, expiration=None, timeout=None,
                confirm_timeout=None,
                **properties):
        """Publish message to the specified exchange.

        Arguments:
        ---------
            body (Any): Message body.
            routing_key (str): Message routing key.
            delivery_mode (enum): See :attr:`delivery_mode`.
            mandatory (bool): Currently not supported.
            immediate (bool): Currently not supported.
            priority (int): Message priority. A number between 0 and 9.
            content_type (str): Content type. Default is auto-detect.
            content_encoding (str): Content encoding. Default is auto-detect.
            serializer (str): Serializer to use. Default is auto-detect.
            compression (str): Compression method to use.  Default is none.
            headers (Dict): Mapping of arbitrary headers to pass along
                with the message body.
            exchange (kombu.entity.Exchange, str): Override the exchange.
                Note that this exchange must have been declared.
            declare (Sequence[EntityT]): Optional list of required entities
                that must have been declared before publishing the message.
                The entities will be declared using
                :func:`~kombu.common.maybe_declare`.
            retry (bool): Retry publishing, or declaring entities if the
                connection is lost.
            retry_policy (Dict): Retry configuration, this is the keywords
                supported by :meth:`~kombu.Connection.ensure`.
            expiration (float): A TTL in seconds can be specified per message.
                Default is no expiration.
            timeout (float): Set timeout to wait maximum timeout second
                for message to publish.
            confirm_timeout (float): Set confirm timeout to wait maximum timeout second
                for message to confirm publishing if the channel is set to confirm publish mode.
            ``**properties`` (Any): Additional message properties, see AMQP spec.
        """
        _publish = self._publish

        declare = [] if declare is None else declare
        headers = {} if headers is None else headers
        retry_policy = {} if retry_policy is None else retry_policy
        routing_key = self.routing_key if routing_key is None else routing_key
        compression = self.compression if compression is None else compression

        exchange_name, properties['delivery_mode'] = self._delivery_details(
            exchange or self.exchange, delivery_mode,
        )

        if expiration is not None:
            properties['expiration'] = str(int(expiration * 1000))

        body, content_type, content_encoding = self._prepare(
            body, serializer, content_type, content_encoding,
            compression, headers)

        if self.auto_declare and self.exchange.name:
            if self.exchange not in declare:
                # XXX declare should be a Set.
                declare.append(self.exchange)

        if retry:
            self.connection.transport_options.update(retry_policy)
            _publish = self.connection.ensure(self, _publish, **retry_policy)
        return _publish(
            body, priority, content_type, content_encoding,
            headers, properties, routing_key, mandatory, immediate,
            exchange_name, declare, timeout, confirm_timeout, retry, retry_policy
        )

    def _publish(self, body, priority, content_type, content_encoding,
                 headers, properties, routing_key, mandatory,
                 immediate, exchange, declare, timeout=None, confirm_timeout=None, retry=False, retry_policy=None):
        retry_policy = {} if retry_policy is None else retry_policy
        if declare:
            maybe_declare = self.maybe_declare
            for entity in declare:
                maybe_declare(entity, retry=retry, **retry_policy)

        channel = self.channel
        message = channel.prepare_message(
            body, priority, content_type,
            content_encoding, headers, properties,
        )

        # handle autogenerated queue names for reply_to
        reply_to = properties.get('reply_to')
        if isinstance(reply_to, Queue):
            properties['reply_to'] = reply_to.name
        publish_kwargs = {
            'exchange': exchange,
            'routing_key': routing_key,
            'mandatory': mandatory,
            'immediate': immediate,
            'timeout': timeout,
            'confirm_timeout': confirm_timeout,
        }
        batch = getattr(self._batch_local, 'current', None)
        if batch is not None:
            return batch.publish(channel, message, **publish_kwargs)
        return channel.basic_publish(message, **publish_kwargs)

    def _get_channel(self):
        channel = self._channel
        if isinstance(channel, ChannelPromise):
            channel = self._channel = channel()
            self.exchange.revive(channel)
            if self.on_return:
                channel.events['basic_return'].add(self.on_return)
        return channel

    def _set_channel(self, channel):
        self._channel = channel

    channel = property(_get_channel, _set_channel)

    def revive(self, channel):
        """Revive the producer after connection loss."""
        if is_connection(channel):
            connection = channel
            self.__connection__ = connection
            channel = ChannelPromise(lambda: connection.default_channel)
        if isinstance(channel, ChannelPromise):
            self._channel = channel
            self.exchange = self.exchange(channel)
        else:
            # Channel already concrete
            self._channel = channel
            if self.on_return:
                self._channel.events['basic_return'].add(self.on_return)
            self.exchange = self.exchange(channel)

    def __enter__(self):
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None
    ) -> None:
        # In case the connection is part of a pool it needs to be
        # replaced in case of an exception
        if self.__connection__ is not None and exc_type is not None:
            if isinstance(self.__connection__, PooledConnection):
                self.__connection__._pool.replace(self.__connection__)

        self.release()

    def release(self):
        pass

    close = release

    def _prepare(self, body, serializer=None, content_type=None,
                 content_encoding=None, compression=None, headers=None):

        # No content_type? Then we're serializing the data internally.
        if not content_type:
            serializer = serializer or self.serializer
            (content_type, content_encoding,
             body) = dumps(body, serializer=serializer)
        else:
            # If the programmer doesn't want us to serialize,
            # make sure content_encoding is set.
            if isinstance(body, str):
                if not content_encoding:
                    content_encoding = 'utf-8'
                body = body.encode(content_encoding)

            # If they passed in a string, we can't know anything
            # about it. So assume it's binary data.
            elif not content_encoding:
                content_encoding = 'binary'

        if compression:
            body, headers['compression'] = compress(body, compression)

        return body, content_type, content_encoding

    @property
    def connection(self):
        try:
            return self.__connection__ or self.channel.connection.client
        except AttributeError:
            pass


class _ConsumerBatchState:
    """State shared by nested consumer batch contexts."""

    def __init__(self, max_size, handler, dimension=None,
                 business_number=None):
        self.max_size = max_size
        self.handler = handler
        self.messages = []
        self.results = []
        self.aborted = False
        self.closed = False
        self.ack_count = 0
        self.deferred_count = 0
        self.dimension = dimension
        self.business_number = business_number
        self._dimension_cache = {}
        self._seen_business_numbers = set()
        self._archived_business_numbers = {}

    def resolve(self, key):
        """Return the dimension row for *key*, querying it at most once."""
        if self.dimension is None:
            return None
        try:
            return self._dimension_cache[key]
        except KeyError:
            pass
        value = self.dimension(key)
        self._dimension_cache[key] = value
        return value

    def add(self, body, message):
        if self.aborted:
            raise RuntimeError('Cannot add to an aborted consume batch')
        if self.closed:
            raise RuntimeError('Consume batch is closed')
        self.messages.append((body, message))
        if len(self.messages) >= self.max_size:
            self.flush()

    def flush(self):
        """Process all collected messages.

        Every message is handled independently.  A message is acknowledged
        only when the handler returns a truthy result, so one missing
        dependency never acknowledges the rest of the batch.
        """
        if self.aborted:
            raise RuntimeError('Cannot flush an aborted consume batch')
        pending, self.messages = self.messages, []
        for index, (body, message) in enumerate(pending):
            try:
                number = self._business_number(body)
                if (number is not None and
                        number in self._seen_business_numbers):
                    archived = self._archived_business_numbers.get(number)
                    if archived:
                        self.results.append((message, True))
                        message.ack()
                        self.ack_count += 1
                        continue
                outcome = self.handler(body, message)
            except Exception:
                # Keep only the messages not processed yet.  Messages
                # already acknowledged above must not be handled twice.
                self.messages = pending[index:]
                raise
            if number is not None:
                self._seen_business_numbers.add(number)
                self._archived_business_numbers[number] = bool(outcome)
            self.results.append((message, outcome))
            if outcome:
                message.ack()
                self.ack_count += 1
            else:
                self.deferred_count += 1

    def _business_number(self, body):
        if self.business_number is None:
            return None
        return self.business_number(body)

    def abort(self):
        # Do not process anything else, but keep the collected deliveries
        # as pending.  They stay unacknowledged and can be redelivered by
        # the broker after the connection/context is restored.
        self.aborted = True
        self.deferred_count += len(self.messages)
        self.messages = []

    def close(self):
        self.closed = True

    @property
    def pending(self):
        return len(self.messages)


class _ConsumerBatch:
    """Context manager returned by :meth:`Consumer.batch`."""

    def __init__(self, consumer, max_size, handler, dimension=None,
                 business_number=None):
        self.consumer = consumer
        self.max_size = max_size
        self.handler = handler
        self.dimension = dimension
        self.business_number = business_number
        self.state = None
        self.is_outermost = False
        self.entered = False
        self.active = False

    def __enter__(self):
        if self.entered:
            raise RuntimeError('Consume batch context cannot be re-entered')
        self.entered = True
        self.active = True

        state = getattr(self.consumer._batch_local, 'current', None)
        if state is None:
            state = _ConsumerBatchState(
                self.max_size, self.handler,
                dimension=self.dimension,
                business_number=self.business_number,
            )
            self.consumer._batch_local.current = state
            self.is_outermost = True
        self.state = state
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        state = self.state
        if state is None:
            return None

        cleanup_error = None
        try:
            if self.is_outermost:
                del self.consumer._batch_local.current

            if exc_type is not None:
                state.abort()
            elif self.is_outermost:
                try:
                    state.flush()
                except BaseException as exc:
                    cleanup_error = exc
            try:
                state.close()
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc
        finally:
            self.active = False

        if exc_type is None and cleanup_error is not None:
            raise cleanup_error
        return None

    def flush(self):
        """Process everything collected so far and continue batching."""
        if not self.active:
            raise RuntimeError('Consume batch context is not active')
        if self.state.aborted:
            raise RuntimeError('Cannot flush an aborted consume batch')
        self.state.flush()

    def resolve(self, key):
        """Resolve a dimension key, querying it at most once per batch."""
        if self.state.aborted:
            raise RuntimeError('Cannot resolve through an aborted batch')
        return self.state.resolve(key)

    @property
    def acknowledged(self):
        return self.state.ack_count

    @property
    def deferred(self):
        return self.state.deferred_count


class Consumer:
    """Message consumer.

    Arguments:
    ---------
        channel (kombu.Connection, ChannelT): see :attr:`channel`.
        queues (Sequence[kombu.Queue]): see :attr:`queues`.
        no_ack (bool): see :attr:`no_ack`.
        auto_declare (bool): see :attr:`auto_declare`
        callbacks (Sequence[Callable]): see :attr:`callbacks`.
        on_message (Callable): See :attr:`on_message`
        on_decode_error (Callable): see :attr:`on_decode_error`.
        prefetch_count (int): see :attr:`prefetch_count`.
    """

    ContentDisallowed = ContentDisallowed

    #: The connection/channel to use for this consumer.
    channel = None

    #: A single :class:`~kombu.Queue`, or a list of queues to
    #: consume from.
    queues = None

    #: Flag for automatic message acknowledgment.
    #: If enabled the messages are automatically acknowledged by the
    #: broker.  This can increase performance but means that you
    #: have no control of when the message is removed.
    #:
    #: Disabled by default.
    no_ack = None

    #: By default all entities will be declared at instantiation, if you
    #: want to handle this manually you can set this to :const:`False`.
    auto_declare = True

    #: List of callbacks called in order when a message is received.
    #:
    #: The signature of the callbacks must take two arguments:
    #: `(body, message)`, which is the decoded message body and
    #: the :class:`~kombu.Message` instance.
    callbacks = None

    #: Optional function called whenever a message is received.
    #:
    #: When defined this function will be called instead of the
    #: :meth:`receive` method, and :attr:`callbacks` will be disabled.
    #:
    #: So this can be used as an alternative to :attr:`callbacks` when
    #: you don't want the body to be automatically decoded.
    #: Note that the message will still be decompressed if the message
    #: has the ``compression`` header set.
    #:
    #: The signature of the callback must take a single argument,
    #: which is the :class:`~kombu.Message` object.
    #:
    #: Also note that the ``message.body`` attribute, which is the raw
    #: contents of the message body, may in some cases be a read-only
    #: :class:`buffer` object.
    on_message = None

    #: Callback called when a message can't be decoded.
    #:
    #: The signature of the callback must take two arguments: `(message,
    #: exc)`, which is the message that can't be decoded and the exception
    #: that occurred while trying to decode it.
    on_decode_error = None

    #: List of accepted content-types.
    #:
    #: An exception will be raised if the consumer receives
    #: a message with an untrusted content type.
    #: By default all content-types are accepted, but not if
    #: :func:`kombu.disable_untrusted_serializers` was called,
    #: in which case only json is allowed.
    accept = None

    #: Initial prefetch count
    #:
    #: If set, the consumer will set the prefetch_count QoS value at startup.
    #: Can also be changed using :meth:`qos`.
    prefetch_count = None

    #: Mapping of queues we consume from.
    _queues = None

    _tags = count(1)  # global

    def __init__(self, channel, queues=None, no_ack=None, auto_declare=None,
                 callbacks=None, on_decode_error=None, on_message=None,
                 accept=None, prefetch_count=None, tag_prefix=None):
        self.channel = channel
        self.queues = maybe_list(queues or [])
        self.no_ack = self.no_ack if no_ack is None else no_ack
        self.callbacks = (self.callbacks or [] if callbacks is None
                          else callbacks)
        self.on_message = on_message
        self.tag_prefix = tag_prefix
        self._active_tags = {}
        self._active_queue_no_ack = {}
        if auto_declare is not None:
            self.auto_declare = auto_declare
        if on_decode_error is not None:
            self.on_decode_error = on_decode_error
        self.accept = prepare_accept_content(accept)
        self.prefetch_count = prefetch_count
        self._batch_local = local()

        if self.channel:
            self.revive(self.channel)

    def batch(self, handler=None, max_size=1, *,
              dimension=None, business_number=None):
        """Group received messages into a batch with per-item acknowledgement.

        The *handler* is called as ``handler(body, message)`` for every
        received message.  Returning a truthy value acknowledges that
        message; returning a falsey value leaves it unacknowledged so it can
        be redelivered after the connection is restored.  Messages are
        processed independently, so a deferred item never acknowledges the
        rest of the batch.

        The batch is flushed when leaving the outermost context, or earlier
        once *max_size* messages have been collected.  An explicit
        :meth:`_ConsumerBatch.flush` can be used to process the current batch
        and keep collecting.

        :param handler: Callable receiving ``(body, message)`` and returning
            whether the message may be acknowledged.
        :param max_size: Number of messages collected before a flush. Must be
            a positive integer.
        :param dimension: Optional callable ``dimension(key)`` used to resolve
            a location key.  Each distinct key is resolved at most once while
            the batch is active.  The batch exposes the cached result through
            ``batch.resolve(key)`` for the handler.
        :param business_number: Optional callable ``business_number(body)``
            returning the archive identity.  When given, a repeated business
            number inside the same batch is handled by the handler only once;
            duplicate deliveries are acknowledged without being processed
            again when they are known to be archived.
        """
        if handler is None:
            raise TypeError('handler is required')
        if not callable(handler):
            raise TypeError('handler must be callable')
        if dimension is not None and not callable(dimension):
            raise TypeError('dimension must be callable')
        if business_number is not None and not callable(business_number):
            raise TypeError('business_number must be callable')
        if (isinstance(max_size, bool) or
                not isinstance(max_size, int) or max_size <= 0):
            raise ValueError('max_size must be a positive integer')
        return _ConsumerBatch(
            self, max_size, handler,
            dimension=dimension,
            business_number=business_number,
        )

    @property
    def queues(self):  # noqa
        return list(self._queues.values())

    @queues.setter
    def queues(self, queues):
        self._queues = {q.name: q for q in queues}

    def revive(self, channel):
        """Revive consumer after connection loss."""
        previous_no_ack = self._active_queue_no_ack.copy()
        self._active_tags.clear()
        self._active_queue_no_ack.clear()
        channel = self.channel = maybe_channel(channel)
        # modify dict size while iterating over it is not allowed
        for qname, queue in list(self._queues.items()):
            # name may have changed after declare
            self._queues.pop(qname, None)
            queue = self._queues[queue.name] = queue(self.channel)
            queue.revive(channel)

        if self.auto_declare:
            self.declare()

        if self.prefetch_count is not None:
            self.qos(prefetch_count=self.prefetch_count)

        # re-register the AMQP consumers, but only for queues that were
        # actually being consumed from before (not merely registered).
        self._consume_previously_active(previous_no_ack)

    def declare(self):
        """Declare queues, exchanges and bindings.

        Note:
        ----
            This is done automatically at instantiation
            when :attr:`auto_declare` is set.
        """
        for queue in self._queues.values():
            queue.declare()

    def register_callback(self, callback):
        """Register a new callback to be called when a message is received.

        Note:
        ----
            The signature of the callback needs to accept two arguments:
            `(body, message)`, which is the decoded message body
            and the :class:`~kombu.Message` instance.
        """
        self.callbacks.append(callback)

    def __enter__(self):
        self.consume()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None
    ) -> None:
        if self.channel and self.channel.connection:
            conn_errors = self.channel.connection.client.connection_errors
            if not isinstance(exc_val, conn_errors):
                try:
                    self.cancel()
                except Exception:
                    pass

    def add_queue(self, queue):
        """Add a queue to the list of queues to consume from.

        Note:
        ----
            This will not start consuming from the queue,
            for that you will have to call :meth:`consume` after.
        """
        queue = queue(self.channel)
        if self.auto_declare:
            queue.declare()
        self._queues[queue.name] = queue
        return queue

    def consume(self, no_ack=None):
        """Start consuming messages.

        Can be called multiple times, but note that while it
        will consume from new queues added since the last call,
        it will not cancel consuming from removed queues (
        use :meth:`cancel_by_queue`).

        Arguments:
        ---------
            no_ack (bool): See :attr:`no_ack`.
        """
        no_ack = self.no_ack if no_ack is None else no_ack
        self._consume_queues(
            {queue.name: no_ack for queue in self._queues.values()}
        )

    def _consume_previously_active(self, active_no_ack):
        """Start consuming only from the given, previously active queues.

        Unlike :meth:`consume`, this will not start consuming from
        queues that were registered (e.g. via :meth:`add_queue`) but
        never actually consumed from, and it restores each queue's
        own effective ``no_ack`` value instead of applying one value
        to every queue.

        Arguments:
        ---------
            active_no_ack (dict): Mapping of queue name to the
                ``no_ack`` value it was consumed with.
        """
        # thin wrapper kept for readability/intent at the revive() call site
        self._consume_queues(active_no_ack)

    def _consume_queues(self, no_ack_by_queue):
        queues = [
            q for q in self._queues.values() if q.name in no_ack_by_queue
        ]
        if not queues:
            return
        H, T = queues[:-1], queues[-1]
        for queue in H:
            self._basic_consume(
                queue, no_ack=no_ack_by_queue[queue.name], nowait=True
            )
        self._basic_consume(
            T, no_ack=no_ack_by_queue[T.name], nowait=False
        )

    def cancel(self):
        """End all active queue consumers.

        Note:
        ----
            This does not affect already delivered messages, but it does
            mean the server will not send any more messages for this consumer.
        """
        cancel = self.channel.basic_cancel
        for tag in self._active_tags.values():
            cancel(tag)
        self._active_tags.clear()
        self._active_queue_no_ack.clear()

    close = cancel

    def cancel_by_queue(self, queue):
        """Cancel consumer by queue name."""
        qname = queue.name if isinstance(queue, Queue) else queue
        self._active_queue_no_ack.pop(qname, None)
        try:
            tag = self._active_tags.pop(qname)
        except KeyError:
            pass
        else:
            self.channel.basic_cancel(tag)
        finally:
            self._queues.pop(qname, None)

    def consuming_from(self, queue):
        """Return :const:`True` if currently consuming from queue'."""
        name = queue
        if isinstance(queue, Queue):
            name = queue.name
        return name in self._active_tags

    def purge(self):
        """Purge messages from all queues.

        Warning:
        -------
            This will *delete all ready messages*, there is no undo operation.
        """
        return sum(queue.purge() for queue in self._queues.values())

    def flow(self, active):
        """Enable/disable flow from peer.

        This is a simple flow-control mechanism that a peer can use
        to avoid overflowing its queues or otherwise finding itself
        receiving more messages than it can process.

        The peer that receives a request to stop sending content
        will finish sending the current content (if any), and then wait
        until flow is reactivated.
        """
        self.channel.flow(active)

    def qos(self, prefetch_size=0, prefetch_count=0, apply_global=False):
        """Specify quality of service.

        The client can request that messages should be sent in
        advance so that when the client finishes processing a message,
        the following message is already held locally, rather than needing
        to be sent down the channel. Prefetching gives a performance
        improvement.

        The prefetch window is Ignored if the :attr:`no_ack` option is set.

        Arguments:
        ---------
            prefetch_size (int): Specify the prefetch window in octets.
                The server will send a message in advance if it is equal to
                or smaller in size than the available prefetch size (and
                also falls within other prefetch limits). May be set to zero,
                meaning "no specific limit", although other prefetch limits
                may still apply.

            prefetch_count (int): Specify the prefetch window in terms of
                whole messages.

            apply_global (bool): Apply new settings globally on all channels.
        """
        return self.channel.basic_qos(prefetch_size,
                                      prefetch_count,
                                      apply_global)

    def recover(self, requeue=False):
        """Redeliver unacknowledged messages.

        Asks the broker to redeliver all unacknowledged messages
        on the specified channel.

        Arguments:
        ---------
            requeue (bool): By default the messages will be redelivered
                to the original recipient. With `requeue` set to true, the
                server will attempt to requeue the message, potentially then
                delivering it to an alternative subscriber.
        """
        return self.channel.basic_recover(requeue=requeue)

    def receive(self, body, message):
        """Method called when a message is received.

        This dispatches to the registered :attr:`callbacks`.

        Arguments:
        ---------
            body (Any): The decoded message body.
            message (~kombu.Message): The message instance.

        Raises
        ------
            NotImplementedError: If no consumer callbacks have been
                registered.
        """
        callbacks = self.callbacks
        if not callbacks:
            raise NotImplementedError('Consumer does not have any callbacks')
        [callback(body, message) for callback in callbacks]

    def _basic_consume(self, queue, consumer_tag=None,
                       no_ack=no_ack, nowait=True):
        tag = self._active_tags.get(queue.name)
        if tag is None:
            no_ack = queue.no_ack if no_ack is None else no_ack
            tag = self._add_tag(queue, consumer_tag)
            self._active_queue_no_ack[queue.name] = no_ack
            queue.consume(tag, self._receive_callback,
                          no_ack=no_ack, nowait=nowait)
        return tag

    def _add_tag(self, queue, consumer_tag=None):
        tag = consumer_tag or '{}{}'.format(
            self.tag_prefix, next(self._tags))
        self._active_tags[queue.name] = tag
        return tag

    def _receive_callback(self, message):
        accept = self.accept
        on_m, channel, decoded = self.on_message, self.channel, None
        batch = getattr(self._batch_local, 'current', None)
        try:
            m2p = getattr(channel, 'message_to_python', None)
            if m2p:
                message = m2p(message)
            if accept is not None:
                message.accept = accept
            if message.errors:
                return message._reraise_error(self.on_decode_error)
            decoded = None if on_m else message.decode()
        except Exception as exc:
            if not self.on_decode_error:
                raise
            self.on_decode_error(message, exc)
        else:
            if batch is not None:
                return batch.add(decoded, message)
            return on_m(message) if on_m else self.receive(decoded, message)

    def __repr__(self):
        return f'<{type(self).__name__}: {self.queues}>'

    @property
    def connection(self):
        try:
            return self.channel.connection.client
        except AttributeError:
            pass
