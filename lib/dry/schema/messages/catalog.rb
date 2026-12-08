# frozen_string_literal: true

require "digest"
require "thread"

module Dry
  module Schema
    module Messages
      # Process-wide store for sharing message catalogs between processors.
      #
      # Catalogs are keyed by backend class, effective backend options and the raw content of
      # every load path. Processors configured with the same signed content resolve to the same
      # catalog, while content republished under the same path becomes a different key instead
      # of being masked by, or masking, an older revision.
      #
      # A build is claimed per content key, so concurrent readers of one signed catalog share
      # one build. A read failure is shared too and permits exactly one retry for that same
      # content. Should the revision change between the two, it has its own key and therefore
      # its own claim: an exhausted failure of the old content can never mask the new one.
      #
      # Builds run on their own thread: callers only wait, so a cancelled waiter cannot abort
      # the build or fail the others. A claim holds the build body rather than its thread, so
      # a claim left behind by an interrupted starter is adopted by the next reader.
      #
      # Catalog values are held weakly, and a catalog holds its own keys. Once the last
      # processor referencing a retired catalog is released, its cache entry becomes
      # unreachable and is reclaimed on GC instead of accumulating per revision.
      #
      # @api private
      module Catalog
        # Failed build attempts allowed for one entry: the initial attempt plus one retry
        MAX_ATTEMPTS = 2

        # Number of entries with recorded failures; failures alone can't grow without limit
        MAX_FAILURES = 1024

        # Number of recently observed load paths kept for read avoidance
        MAX_SOURCES = 64

        # Guards every mutable structure in this module
        MUTEX = ::Mutex.new

        # One load path observed at one revision
        class Source
          # @api private
          attr_reader :path, :signature, :bytes, :digest, :error

          # @api private
          def initialize(path, signature, bytes, digest, error)
            @path = path
            @signature = signature
            @bytes = bytes
            @digest = digest
            @error = error
            freeze
          end

          # @api private
          def readable?
            !bytes.nil?
          end

          # @api private
          def content
            readable? ? digest : "unreadable:#{signature.inspect}"
          end
        end

        # The observed revision of every load path for one resolution
        class Snapshot
          # @api private
          attr_reader :sources, :backend, :options

          # @api private
          def initialize(sources, backend, options)
            @sources = sources
            @backend = backend
            @options = options
          end

          # Re-read sources that could not be read when this snapshot was taken
          #
          # A transient read failure is retried on the shared build thread, not once per caller.
          #
          # @api private
          def refresh!
            @sources = @sources.map { |source|
              source.readable? ? source : Catalog.source(source.path, force: true)
            }

            self
          end

          # @api private
          def readable?
            sources.all?(&:readable?)
          end

          # Content of the observed source for a path
          #
          # @api private
          def content(path)
            source = sources.find { |source| source.path == path.to_s }

            raise ::KeyError, "no observed source for #{path}" unless source
            raise source.error unless source.readable?

            source.bytes
          end

          # Content-based key: identical signed content resolves to one catalog
          #
          # @api private
          def content_key
            return @content_key if defined?(@content_key)

            fingerprint = ::Digest::SHA256.new
            fingerprint.update(Catalog.backend_identity(backend))
            fingerprint.update(Catalog.serialize(options))
            sources.each { |source|
              fingerprint.update(source.path)
              fingerprint.update(source.content)
            }

            @content_key = -fingerprint.hexdigest
          end

          # Revision-based key: one path at one observed stat signature
          #
          # @api private
          def revision_key
            return @revision_key if defined?(@revision_key)

            fingerprint = ::Digest::SHA256.new
            fingerprint.update(Catalog.backend_identity(backend))
            fingerprint.update(Catalog.serialize(options))
            sources.each { |source|
              fingerprint.update(source.path)
              fingerprint.update(source.signature.inspect)
            }

            @revision_key = -fingerprint.hexdigest
          end

          # @api private
          def key
            readable? ? content_key : revision_key
          end
        end

        # A build claimed by one caller and awaited by the rest
        #
        # The claim holds the build body, not its thread, so any reader can adopt a claim whose
        # starter was interrupted before the build got going. Waiting is interruptible; a
        # cancelled waiter simply re-checks the claim table instead of stranding the others.
        #
        # @api private
        class Claim
          # @api private
          attr_reader :key, :catalog, :error

          # @api private
          attr_writer :build

          # @api private
          def initialize(key, epoch)
            @key = key
            @epoch = epoch
            @mutex = ::Mutex.new
            @condition = ::ConditionVariable.new
            @done = false
            @catalog = nil
            @error = nil
            @thread = nil
            @build = nil
          end

          # @api private
          attr_reader :epoch

          # Start the recorded build at most once, by whoever gets there first
          #
          # @api private
          def begin
            build = @mutex.synchronize do
              return if @thread

              @build
            end

            claim = self

            @thread = ::Thread.new do
              ::Thread.current.report_on_exception = false

              begin
                catalog = build.call
              rescue ::Exception => error
                Catalog.publish_failure(claim, error)
              else
                Catalog.publish_success(claim, catalog)
              end
            end

            @thread.report_on_exception = false
            @thread
          end

          # @api private
          def started?
            @mutex.synchronize { !@thread.nil? }
          end

          # Wait for an outcome; returns false when waiting was interrupted
          #
          # @api private
          def wait
            @mutex.synchronize do
              until @done
                @condition.wait(@mutex)
              end

              true
            end
          rescue ::Exception
            false
          end

          # @api private
          def finish(catalog, error)
            @mutex.synchronize do
              @catalog = catalog
              @error = error
              @done = true
              @condition.broadcast
            end
          end
        end

        # content key => catalog (weak)
        @catalogs = ::ObjectSpace::WeakMap.new

        # content key => in-flight claim
        @claims = ::Hash.new

        # content key => [failed attempts, terminal error or nil]
        @failures = ::Hash.new

        # path => most recently observed revision
        @sources = ::Hash.new

        # cache and builder statistics
        @stats = ::Hash.new(0)

        # bumped whenever all state is purged; stale builders can't publish into a new epoch
        @epoch = 0

        class << self
          # Fetch, or build once, the catalog for the given backend and options
          #
          # @api private
          def fetch(backend, options, &build)
            loop do
              snapshot = snapshot(backend, options)
              key = snapshot.key

              catalog = nil
              claim = nil
              owner = false

              MUTEX.synchronize do
                if (catalog = @catalogs[key])
                  @stats[:hits] += 1
                elsif (pending = @claims[key])
                  @stats[:waits] += 1
                  claim = pending
                elsif (failure = exhausted(key))
                  @stats[:rejections] += 1
                  raise failure
                else
                  @stats[:misses] += 1
                  claim = @claims[key] = Claim.new(key, @epoch)
                  claim.build = proc { build.call(snapshot.refresh!, key) }
                  owner = true
                end
              end

              return catalog if catalog

              claim.begin if owner || !claim.started?

              return claim.catalog if claim.wait && claim.catalog

              # A failed build loops once more while its retry budget allows; callers sharing
              # that failure contend for the single retry through the same claim table. If the
              # revision changed meanwhile, its different key starts a fresh claim instead.
            end
          end

          # Observe a load path at its current revision
          #
          # @api private
          def source(path, force: false)
            path = path.to_s

            MUTEX.synchronize do
              signature = signature_for(path)
              cached = @sources[path]

              if !force && cached && cached.signature == signature
                return cached
              end

              observed = observe(path, signature)
              @sources[path] = observed
              prune_sources!
              observed
            end
          end

          # Record a successful shared build
          #
          # @api private
          def publish_success(claim, catalog)
            key = catalog.instance_variable_get(:@__dry_schema_catalog_key__) || claim.key

            MUTEX.synchronize do
              @catalogs[key] = catalog if claim.epoch == @epoch

              @claims.delete(claim.key) if @claims[claim.key].equal?(claim)
              @failures.delete(claim.key)
              @stats[:builds] += 1
            end

            claim.finish(catalog, nil)
          end

          # Record a failed shared build
          #
          # @api private
          def publish_failure(claim, error)
            MUTEX.synchronize do
              record_failure(claim.key, claim, error) if claim.epoch == @epoch
            end

            claim.finish(nil, error)
          end

          # Store a freshly built catalog under the content key of its snapshot
          #
          # @api private
          def tag(catalog, snapshot)
            catalog.instance_variable_set(:@__dry_schema_catalog_key__, snapshot.content_key)
            catalog
          end

          # Purge every cached catalog, claim, source and failure
          #
          # @api private
          def reset!
            MUTEX.synchronize do
              @catalogs = ::ObjectSpace::WeakMap.new
              @claims.clear
              @failures.clear
              @sources.clear
              @stats = ::Hash.new(0)
              @epoch += 1
            end
          end

          # Number of catalogs currently registered
          #
          # @api private
          def size
            MUTEX.synchronize { @catalogs.size }
          end

          # Number of content keys with an in-flight build
          #
          # @api private
          def pending
            MUTEX.synchronize { @claims.size }
          end

          # Number of failed attempts recorded for an entry
          #
          # @api private
          def attempts(entry)
            MUTEX.synchronize { @failures[entry]&.first.to_i }
          end

          # Successful shared builds so far
          #
          # @api private
          def builds
            MUTEX.synchronize { @stats[:builds] }
          end

          # Failed shared builds so far
          #
          # @api private
          def failures
            MUTEX.synchronize { @stats[:failures] }
          end

          # Cache hit, miss, wait and rejection counts
          #
          # @api private
          def stats
            MUTEX.synchronize { @stats.dup }
          end

          # @api private
          def snapshot(backend, options)
            Snapshot.new(paths(options).map { |path| source(path) }, backend, options)
          end

          # @api private
          def paths(options)
            load_paths = options[:load_paths]
            load_paths.respond_to?(:to_a) ? load_paths.to_a : [load_paths].compact
          end

          # @api private
          def backend_identity(backend)
            if backend.is_a?(::Class)
              name = backend.name
              name && !name.empty? ? name : "anonymous-class:#{backend.object_id}"
            else
              "#{backend.class.name}:#{backend.object_id}"
            end
          end

          # @api private
          def serialize(options)
            options
              .reject { |key, _| key.equal?(:load_paths) }
              .sort_by { |key, _| key.to_s }
              .map { |key, value| "#{key}=#{value.inspect}" }
              .join("\n")
          end

          private

          # @api private
          def record_failure(key, claim, error)
            return unless @claims[key].equal?(claim)

            attempts, = @failures[key]
            attempts = attempts.to_i + 1
            @failures[key] = [attempts, attempts >= MAX_ATTEMPTS ? error : nil]

            @claims.delete(key)
            @stats[:failures] += 1
            prune_failures!
          end

          # @api private
          def exhausted(entry)
            attempts, error = @failures[entry]
            error if error && attempts >= MAX_ATTEMPTS
          end

          # @api private
          def observe(path, signature)
            bytes = ::File.binread(path)
            digest = ::Digest::SHA256.hexdigest(bytes)

            Source.new(path, signature, bytes.freeze, -digest, nil)
          rescue ::SystemCallError, ::IOError => error
            Source.new(path, signature, nil, nil, error)
          end

          # @api private
          def signature_for(path)
            stat = ::File.stat(path)

            [stat.dev, stat.ino, stat.size, stat.mtime.to_r, stat.ctime.to_r]
          rescue ::SystemCallError => error
            [:error, error.class.name, error.errno]
          end

          # @api private
          def prune_failures!
            while @failures.size > MAX_FAILURES
              @failures.shift
            end
          end

          # @api private
          def prune_sources!
            while @sources.size > MAX_SOURCES
              @sources.shift
            end
          end
        end
      end
    end
  end
end
