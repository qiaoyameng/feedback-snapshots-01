# frozen_string_literal: true

require "digest"
require "fileutils"
require "securerandom"
require "set"
require "stringio"
require "time"

begin
  require "net/ftp"
rescue LoadError
  require_relative "net/ftp"
end

# FTP 到货账 (FTP arrival ledger).
#
# This library implements the arrival bookkeeping described by the
# GSB1109-PERSONAL-62842 scenario:
#
# * Several suppliers (供方) may deliver byte-identical originals (原件).
#   Originals are stored content-addressed by SHA-256, so identical bytes
#   share a single physical object.
# * Every successful delivery creates an immutable sign-off record (签收记录)
#   carrying the supplier, the FTP directory (目录), the archive number
#   (档号) and a monotonically increasing revision (修订号).
# * The current page for an archive points at the highest revision that was
#   actually ingested successfully, regardless of arrival order.
# * Published financial reports (财务报表) pin the exact original that was
#   frozen at publication time. The pinned bytes stay readable after the
#   supplier withdraws an old revision.
# * A report reference is released only when finance revokes the report.
# * Garbage collection reclaims only content objects that have no reference
#   from history (sign-off records), the current pointer or a live report.
# * A transfer that never receives a successful FTP reply (a half upload)
#   creates neither a sign-off nor a reference.
module FtpArrivalLedger
  VERSION = "1.0.0"

  class Error < StandardError; end
  class ValidationError < Error; end
  class ConflictError < ValidationError; end
  class UnknownRevisionError < Error; end
  class UnknownReportError < Error; end
  class ReportRevokedError < Error; end
  class MissingOriginalError < Error; end
  class DeliveryError < Error; end
  class IncompleteUploadError < DeliveryError; end
  class ReceiptRejectedError < Error; end

  module_function

  def digest_of(bytes)
    Digest::SHA256.hexdigest(normalize_bytes(bytes))
  end

  def normalize_bytes(content)
    if content.respond_to?(:read)
      data = content.read
      content.rewind if content.respond_to?(:rewind)
      data
    else
      content.to_s
    end.dup.force_encoding(Encoding::ASCII_8BIT)
  end

  def key_part(value)
    value.to_s
  end

  def revision_rank(revision)
    text = revision.to_s
    if text =~ /\A\d+\z/
      [0, text.to_i, text]
    else
      [1, 0, text]
    end
  end

  # Natural key of a revision chain: supplier + directory + archive number.
  ChainKey = Struct.new(:supplier, :directory, :archive_no, keyword_init: true) do
    def cache_key
      [supplier, directory, archive_no].map { |part| FtpArrivalLedger.key_part(part) }.join("\u0000")
    end
  end

  # Natural key of one sign-off revision: chain key plus revision number.
  RevisionKey = Struct.new(:supplier, :directory, :archive_no, :revision, keyword_init: true) do
    def chain
      ChainKey.new(supplier: supplier, directory: directory, archive_no: archive_no)
    end

    def cache_key
      [supplier, directory, archive_no, revision].map { |part| FtpArrivalLedger.key_part(part) }.join("\u0000")
    end

    def revision_rank
      FtpArrivalLedger.revision_rank(revision)
    end
  end

  # A persisted sign-off record (签收记录). Records are immutable once
  # created; withdrawal only records a recall marker.
  Signoff = Struct.new(
    :id, :seq, :supplier, :directory, :archive_no, :revision,
    :digest, :size, :receipt_code, :received_at, :withdrawn_at,
    keyword_init: true
  ) do
    def key
      RevisionKey.new(supplier: supplier, directory: directory,
                       archive_no: archive_no, revision: revision)
    end

    def withdrawn?
      !withdrawn_at.nil?
    end

    def success?
      code = receipt_code.to_s
      code.empty? || code.start_with?("2")
    end

    def to_h
      super
    end
  end

  # The FTP success receipt (成功回单) that gates sign-off creation.
  Receipt = Struct.new(
    :supplier, :directory, :archive_no, :revision,
    :digest, :size, :code, :message, :received_at,
    keyword_init: true
  ) do
    def key
      RevisionKey.new(supplier: supplier, directory: directory,
                       archive_no: archive_no, revision: revision)
    end

    def success?
      code.to_s.start_with?("2")
    end

    def self.coerce(receipt)
      return receipt if receipt.is_a?(Receipt)

      if receipt.is_a?(Hash)
        normalized = {}
        receipt.each do |name, value|
          normalized[name.to_sym] = value
        end
        new(
          supplier: normalized[:supplier],
          directory: normalized[:directory] || normalized[:dir],
          archive_no: normalized[:archive_no] || normalized[:archive],
          revision: normalized[:revision] || normalized[:rev],
          digest: normalized[:digest] || normalized[:sha256],
          size: normalized[:size] || normalized[:bytesize],
          code: normalized[:code] || normalized[:reply_code] || "226",
          message: normalized[:message] || normalized[:reply_message],
          received_at: normalized[:received_at]
        )
      else
        raise ValidationError, "cannot coerce #{receipt.inspect} into a Receipt"
      end
    end
  end

  # A published financial report (财务报表) pinning one original.
  Report = Struct.new(
    :id, :supplier, :directory, :archive_no, :revision, :digest,
    :frozen_at, :revoked_at,
    keyword_init: true
  ) do
    def key
      RevisionKey.new(supplier: supplier, directory: directory,
                       archive_no: archive_no, revision: revision)
    end

    def active?
      revoked_at.nil?
    end
  end

  # Record of a supplier withdrawing (撤回) an old revision.
  Withdrawal = Struct.new(
    :supplier, :directory, :archive_no, :revision, :at, :reason,
    keyword_init: true
  )

  IngestionResult = Struct.new(:signoff, :created, :receipt) do
    def created?
      created
    end
  end

  Delivery = Struct.new(:signoff, :created, :receipt, :remote_path) do
    def created?
      created
    end
  end

  GarbageCollectionResult = Struct.new(:reclaimed_digests, :removed_temp_files) do
    def reclaimed_count
      reclaimed_digests.length
    end

    def removed_temp_count
      removed_temp_files.length
    end
  end

  # Content-addressed store for immutable originals plus a staging area.
  #
  # With a +root+ directory the objects live under
  # +root/objects/<first-two-hex>/<sha256>+ and staging files under
  # +root/tmp+. Without a root the store is in-memory, which is convenient
  # for fast tests. Identical bytes always resolve to one digest and one
  # physical object.
  class ContentStore
    attr_reader :root, :objects_dir, :temp_dir, :memory

    def initialize(root = nil)
      if root.nil?
        @memory = true
        @blobs = {}
        @staged = {}
      else
        @memory = false
        @root = File.expand_path(root)
        @objects_dir = File.join(@root, "objects")
        @temp_dir = File.join(@root, "tmp")
        FileUtils.mkdir_p(@objects_dir)
        FileUtils.mkdir_p(@temp_dir)
      end
    end

    def put(bytes)
      data = FtpArrivalLedger.normalize_bytes(bytes)
      digest = Digest::SHA256.hexdigest(data)
      if @memory
        @blobs[digest] ||= data.dup
      else
        path = object_path(digest)
        unless File.exist?(path)
          FileUtils.mkdir_p(File.dirname(path))
          staging = File.join(@temp_dir, "object-#{digest}-#{SecureRandom.hex(8)}")
          File.binwrite(staging, data)
          File.rename(staging, path)
        end
      end
      digest
    end

    def read(digest)
      if @memory
        @blobs.fetch(digest) do
          raise MissingOriginalError, "original #{digest} is not in the content store"
        end
      else
        path = object_path(digest)
        unless File.exist?(path)
          raise MissingOriginalError, "original #{digest} is not in the content store"
        end
        File.binread(path)
      end
    end

    def exists?(digest)
      if @memory
        @blobs.key?(digest)
      else
        File.exist?(object_path(digest))
      end
    end

    def size(digest)
      if @memory
        @blobs[digest]&.bytesize
      else
        path = object_path(digest)
        File.exist?(path) ? File.size(path) : nil
      end
    end

    def digests
      if @memory
        @blobs.keys
      else
        return [] unless File.directory?(@objects_dir)

        Dir.glob(File.join(@objects_dir, "*", "*")).map { |path| File.basename(path) }
      end
    end

    def delete(digest)
      if @memory
        @blobs.delete(digest)
      else
        path = object_path(digest)
        return false unless File.exist?(path)

        File.delete(path)
        shard = File.dirname(path)
        Dir.rmdir(shard) if Dir.exist?(shard) && Dir.children(shard).empty?
        true
      end
    end

    def object_path(digest)
      File.join(@objects_dir, digest[0, 2], digest)
    end

    # Write a transient staging/partial piece (for example a half upload
    # salvaged locally). Staged pieces are never addressable originals.
    def stage_temp(name, bytes)
      data = FtpArrivalLedger.normalize_bytes(bytes)
      if @memory
        @staged[name.to_s] = data.dup
      else
        File.binwrite(File.join(@temp_dir, File.basename(name.to_s)), data)
      end
      name.to_s
    end

    def temp_entries
      if @memory
        @staged.keys
      else
        return [] unless File.directory?(@temp_dir)

        Dir.children(@temp_dir).sort
      end
    end

    def remove_temp(name)
      if @memory
        @staged.delete(name.to_s)
      else
        path = File.join(@temp_dir, File.basename(name.to_s))
        File.delete(path) if File.exist?(path)
      end
    end

    # Remove every leftover staging file. Returns the removed names.
    def sweep_temp!
      if @memory
        names = @staged.keys
        @staged.clear
        names
      else
        names = temp_entries
        names.each { |name| File.delete(File.join(@temp_dir, name)) }
        names
      end
    end
  end

  # The arrival ledger: sign-off records, current revision pointers,
  # frozen reports, reference accounting and garbage collection.
  class Ledger
    attr_reader :store, :clock

    def initialize(root: nil, store: nil, clock: -> { Time.now })
      @store = store || ContentStore.new(root)
      @clock = clock
      @signoffs = {}
      @chain_revision_keys = Hash.new { |hash, chain_key| hash[chain_key] = [] }
      @current_keys = {}
      @reports = {}
      @withdrawals = []
      @references = Hash.new { |hash, digest| hash[digest] = Set.new }
      @sequence = 0
    end

    # Record a confirmed arrival from an FTP success receipt. This is the
    # single ingestion gate: a receipt whose reply code is not 2xx raises
    # and creates nothing. Replaying the same natural key is idempotent.
    def record_receipt(receipt, content = nil)
      receipt = Receipt.coerce(receipt)
      unless receipt.success?
        raise ReceiptRejectedError,
              "FTP receipt for #{receipt.key.cache_key} has non-success code #{receipt.code.inspect}"
      end

      key = receipt.key
      cache_key = key.cache_key
      existing = @signoffs[cache_key]
      if existing
        if receipt.digest && receipt.digest != existing.digest
          raise ConflictError,
                "revision #{cache_key} was already signed off with original #{existing.digest}, " \
                "but the replayed receipt references #{receipt.digest}"
        end
        return IngestionResult.new(existing, false, receipt)
      end

      digest = resolve_digest(receipt, content)
      @sequence += 1
      now = receipt.received_at || @clock.call
      signoff = Signoff.new(
        id: format("SO-%06d", @sequence),
        seq: @sequence,
        supplier: key.supplier.to_s,
        directory: key.directory.to_s,
        archive_no: key.archive_no.to_s,
        revision: key.revision,
        digest: digest,
        size: receipt.size || @store.size(digest),
        receipt_code: receipt.code.to_s,
        received_at: now
      )

      @signoffs[cache_key] = signoff
      @chain_revision_keys[key.chain.cache_key] << cache_key
      add_reference(digest, :history, cache_key)
      update_current_pointer!(key, digest)

      IngestionResult.new(signoff, true, receipt)
    end

    # Direct domain entry for a fully received original. Builds the success
    # receipt internally and delegates to {#record_receipt}.
    def sign_off(supplier:, directory:, archive_no:, revision:, content:,
                 code: "226", message: "226 Transfer complete.", received_at: nil)
      bytes = FtpArrivalLedger.normalize_bytes(content)
      receipt = Receipt.new(
        supplier: supplier,
        directory: directory,
        archive_no: archive_no,
        revision: revision,
        digest: FtpArrivalLedger.digest_of(bytes),
        size: bytes.bytesize,
        code: code,
        message: message,
        received_at: received_at || @clock.call
      )
      record_receipt(receipt, bytes)
    end
    alias_method :receive, :sign_off
    alias_method :ingest, :sign_off
    alias_method :record_arrival, :sign_off

    # Re-deliver a previously observed success receipt (for example a
    # duplicated FTP callback or a replayed 226 reply). Never duplicates a
    # sign-off or a reference.
    def replay_receipt(receipt)
      record_receipt(receipt)
    end
    alias_method :replay, :replay_receipt

    # The sign-off record for one exact revision.
    def find_signoff(supplier, directory, archive_no, revision)
      key = RevisionKey.new(supplier: supplier, directory: directory,
                           archive_no: archive_no, revision: revision)
      @signoffs[key.cache_key]
    end
    alias_method :signoff, :find_signoff

    # The current page for a chain: the highest revision among all
    # successfully ingested sign-offs. Arrival order does not matter, so a
    # late-arriving lower revision never replaces a higher one.
    def current_signoff(supplier, directory, archive_no)
      chain_key = ChainKey.new(supplier: supplier, directory: directory,
                                archive_no: archive_no).cache_key
      revision_key = @current_keys[chain_key]
      revision_key && @signoffs[revision_key]
    end
    alias_method :current, :current_signoff

    # Bytes of the current original for a chain.
    def read_current(supplier, directory, archive_no)
      signoff = current_signoff(supplier, directory, archive_no)
      raise UnknownRevisionError, "no successful revision for #{[supplier, directory, archive_no].join("/")}" unless signoff

      @store.read(signoff.digest)
    end
    alias_method :current_content, :read_current
    alias_method :fetch_current, :read_current

    # All sign-off records of a chain ordered by increasing revision.
    def history(supplier, directory, archive_no)
      chain_key = ChainKey.new(supplier: supplier, directory: directory,
                               archive_no: archive_no).cache_key
      @chain_revision_keys[chain_key].map { |revision_key| @signoffs[revision_key] }
                                     .compact
                                     .sort_by { |signoff| signoff.key.revision_rank }
    end
    alias_method :signoff_history, :history
    alias_method :revisions, :history

    # Sign-off records in the order they were actually received.
    def arrival_history(supplier, directory, archive_no)
      chain_key = ChainKey.new(supplier: supplier, directory: directory,
                               archive_no: archive_no).cache_key
      @chain_revision_keys[chain_key].map { |revision_key| @signoffs[revision_key] }.compact
    end

    def signoff_count
      @signoffs.size
    end

    def withdrawal_records
      @withdrawals.dup
    end

    # Mark an old revision as withdrawn by its supplier. The sign-off history
    # and its reference remain intact (the receipt is an immutable fact);
    # published reports keep their own pinned reference.
    def withdraw_revision(supplier, directory, archive_no, revision, reason: "supplier withdrew the revision", at: nil)
      signoff = find_signoff(supplier, directory, archive_no, revision)
      raise UnknownRevisionError, "cannot withdraw unknown revision #{[supplier, directory, archive_no, revision].join("/")}" unless signoff

      unless signoff.withdrawn?
        signoff.withdrawn_at = at || @clock.call
        @withdrawals << Withdrawal.new(
          supplier: signoff.supplier,
          directory: signoff.directory,
          archive_no: signoff.archive_no,
          revision: signoff.revision,
          at: signoff.withdrawn_at,
          reason: reason
        )
      end
      signoff
    end
    alias_method :withdraw, :withdraw_revision
    alias_method :supplier_withdraws, :withdraw_revision

    # Freeze (publish) a financial report against one exact sign-off. The
    # report pins that original digest and holds a report reference until
    # the report is revoked.
    def freeze_report(report_id, supplier:, directory:, archive_no:, revision:, frozen_at: nil)
      report_id = report_id.to_s
      signoff = find_signoff(supplier, directory, archive_no, revision)
      raise UnknownRevisionError, "cannot freeze report on unknown revision #{[supplier, directory, archive_no, revision].join("/")}" unless signoff

      existing = @reports[report_id]
      if existing
        if existing.digest == signoff.digest && existing.key.cache_key == signoff.key.cache_key
          return existing
        end
        raise ConflictError, "report #{report_id} is already frozen against #{existing.key.cache_key}"
      end

      report = Report.new(
        id: report_id,
        supplier: signoff.supplier,
        directory: signoff.directory,
        archive_no: signoff.archive_no,
        revision: signoff.revision,
        digest: signoff.digest,
        frozen_at: frozen_at || @clock.call
      )
      @reports[report_id] = report
      add_reference(report.digest, :report, report.id)
      report
    end
    alias_method :publish_report, :freeze_report
    alias_method :create_report, :freeze_report
    alias_method :freeze, :freeze_report

    def report(report_id)
      @reports.fetch(report_id.to_s) do
        raise UnknownReportError, "unknown financial report #{report_id.inspect}"
      end
    end

    # Re-read the original pinned by a published report. The bytes stay
    # available after supplier withdrawals and until the report is revoked.
    def read_report(report_id)
      report = self.report(report_id)
      raise ReportRevokedError, "report #{report.id} was revoked; its reference was released" if report.revoked_at

      @store.read(report.digest)
    end
    alias_method :report_content, :read_report
    alias_method :fetch_report, :read_report
    alias_method :read_financial_report, :read_report

    def verify_report(report_id, expected_bytes)
      read_report(report_id) == FtpArrivalLedger.normalize_bytes(expected_bytes)
    end

    # Revoke a financial report and release exactly that report's reference.
    # The report record is retained for audit.
    def revoke_report(report_id, revoked_at: nil)
      report = self.report(report_id)
      unless report.revoked_at
        report.revoked_at = revoked_at || @clock.call
        remove_reference(report.digest, :report, report.id)
      end
      report
    end
    alias_method :cancel_report, :revoke_report
    alias_method :revoke, :revoke_report

    def report_count
      @reports.size
    end

    # Reference accounting -------------------------------------------------

    def reference_entries(digest)
      @references[digest].to_a
    end

    def reference_count(digest)
      @references[digest].size
    end

    def referenced?(digest)
      !@references[digest].empty?
    end

    # Mark-sweep garbage collection. Removes content objects that have no
    # history, current or report reference and sweeps staging leftovers.
    # Shared originals referenced by any sign-off/current/report are kept.
    def garbage_collect!
      live_digests = @references.select { |_digest, refs| !refs.empty? }.keys.to_set
      reclaimed = []
      @store.digests.each do |digest|
        next if live_digests.include?(digest)

        @store.delete(digest)
        reclaimed << digest
      end
      removed_temp = @store.sweep_temp!
      GarbageCollectionResult.new(reclaimed.sort, removed_temp)
    end
    alias_method :gc!, :garbage_collect!
    alias_method :collect_garbage!, :garbage_collect!
    alias_method :reclaim_unreferenced!, :garbage_collect!

    private

    def resolve_digest(receipt, content)
      if content
        bytes = FtpArrivalLedger.normalize_bytes(content)
        computed = Digest::SHA256.hexdigest(bytes)
        if receipt.digest && receipt.digest != computed
          raise ValidationError,
                "receipt digest #{receipt.digest} does not match uploaded content digest #{computed}"
        end
        @store.put(bytes)
      elsif receipt.digest
        unless @store.exists?(receipt.digest)
          raise MissingOriginalError,
                "receipt #{receipt.key.cache_key} references original #{receipt.digest} absent from the store"
        end
        receipt.digest
      else
        raise ValidationError, "cannot record a sign-off without content or a known digest"
      end
    end

    def add_reference(digest, kind, holder)
      @references[digest].add([kind.to_sym, holder.to_s])
    end

    def remove_reference(digest, kind, holder)
      @references.dig(digest)&.delete([kind.to_sym, holder.to_s])
    end

    def update_current_pointer!(key, digest)
      chain_key = key.chain.cache_key
      current_key = @current_keys[chain_key]

      if current_key.nil?
        @current_keys[chain_key] = key.cache_key
        add_reference(digest, :current, chain_key)
        return
      end

      current_signoff = @signoffs[current_key]
      if (key.revision_rank <=> current_signoff.key.revision_rank) > 0
        remove_reference(current_signoff.digest, :current, chain_key)
        add_reference(digest, :current, chain_key)
        @current_keys[chain_key] = key.cache_key
      end
    end
  end

  # FTP transport adapter between a supplier-side FTP service and the
  # {Ledger}. The upload is staged at +remote_path+ (callers point failed
  # attempts at a temporary area). Only when Net::FTP returns after reading
  # the final success reply (226) is the receipt handed to the ledger; any
  # transport failure raises {IncompleteUploadError} and no sign-off or
  # reference is created.
  class FtpGateway
    DEFAULT_BLOCKSIZE = 16_384

    attr_reader :ledger, :host, :port, :username, :password, :passive,
                :blocksize, :ftp_factory

    def initialize(ledger:, host: "127.0.0.1", port: Net::FTP::FTP_PORT,
                   username: "anonymous", password: nil, passive: true,
                   blocksize: DEFAULT_BLOCKSIZE, ftp_factory: nil)
      @ledger = ledger
      @host = host
      @port = port
      @username = username
      @password = password
      @passive = passive
      @blocksize = blocksize
      @ftp_factory = ftp_factory || -> { Net::FTP.new }
    end

    # Upload one revision and, on confirmed success, record its sign-off.
    #
    # @param content [String, IO, nil] the original bytes (or an IO)
    # @param file [String, nil] path to a file whose bytes are uploaded
    # @param remote_path [String, nil] FTP path (defaults to
    #   +directory/archive_no/revision+); pass a temp-area path for staging
    # @return [Delivery]
    def deliver(supplier:, directory:, archive_no:, revision:,
               content: nil, file: nil, remote_path: nil, blocksize: @blocksize,
               &progress)
      bytes = load_bytes(content, file)
      target = remote_path || default_remote_path(directory, archive_no, revision)

      reply = upload_via_ftp(target, bytes, blocksize, &progress)

      receipt = Receipt.new(
        supplier: supplier,
        directory: directory,
        archive_no: archive_no,
        revision: revision,
        digest: FtpArrivalLedger.digest_of(bytes),
        size: bytes.bytesize,
        code: reply[:code],
        message: reply[:message]
      )
      result = @ledger.record_receipt(receipt, bytes)
      Delivery.new(result.signoff, result.created?, receipt, target)
    end
    alias_method :upload, :deliver
    alias_method :send_revision, :deliver
    alias_method :push_revision, :deliver

    def default_remote_path(directory, archive_no, revision)
      File.join(directory.to_s, archive_no.to_s, "r#{revision}")
    end

    private

    def load_bytes(content, file)
      if file
        FtpArrivalLedger.normalize_bytes(File.binread(file))
      elsif content
        FtpArrivalLedger.normalize_bytes(content)
      else
        raise ValidationError, "deliver requires :content or :file"
      end
    end

    def upload_via_ftp(target, bytes, blocksize)
      ftp = @ftp_factory.call
      begin
        ftp.connect(@host, @port) if ftp.respond_to?(:connect)
        ftp.login(@username, @password) if ftp.respond_to?(:login)
        if ftp.respond_to?(:passive=)
          ftp.passive = @passive
        elsif ftp.respond_to?(:passive)
          ftp.passive
        end
        if ftp.respond_to?(:use_pasv_ip=)
          ftp.use_pasv_ip = true
        end
        io = StringIO.new(bytes)
        ftp.storbinary("STOR #{target}", io, blocksize) do |chunk|
          yield(chunk) if block_given?
        end
        {
          code: ftp.respond_to?(:last_response_code) ? (ftp.last_response_code || "226") : "226",
          message: ftp.respond_to?(:last_response) ? (ftp.last_response || "226 Transfer complete.") : "226 Transfer complete."
        }
      rescue StandardError => error
        raise IncompleteUploadError,
              "FTP upload to #{target} did not receive a success reply " \
              "(#{error.class}: #{error.message})"
      ensure
        ftp.close rescue nil
      end
    end
  end

  # One-stop facade composing a {Ledger} and an {FtpGateway}. It exposes the
  # full arrival-book workflow under a single object: FTP-driven revision
  # delivery plus the ledger, report, withdrawal and garbage-collection
  # operations.
  class Service
    attr_reader :ledger, :gateway

    def initialize(root: nil, ledger: nil, host: "127.0.0.1",
                   port: Net::FTP::FTP_PORT, username: "anonymous",
                   password: nil, passive: true, blocksize: FtpGateway::DEFAULT_BLOCKSIZE,
                   ftp_factory: nil)
      @ledger = ledger || Ledger.new(root: root)
      @gateway = FtpGateway.new(
        ledger: @ledger, host: host, port: port, username: username,
        password: password, passive: passive, blocksize: blocksize,
        ftp_factory: ftp_factory
      )
    end

    # Deliver a revision through FTP and record its sign-off on success.
    def upload_revision(**kwargs, &progress)
      @gateway.deliver(**kwargs, &progress)
    end
    alias_method :deliver_revision, :upload_revision

    def sign_off(**kwargs)
      @ledger.sign_off(**kwargs)
    end
    alias_method :receive_revision, :sign_off

    def record_receipt(receipt, content = nil)
      @ledger.record_receipt(receipt, content)
    end

    def replay_receipt(receipt)
      @ledger.replay_receipt(receipt)
    end
    alias_method :replay, :replay_receipt

    def current(supplier, directory, archive_no)
      @ledger.current(supplier, directory, archive_no)
    end

    def read_current(supplier, directory, archive_no)
      @ledger.read_current(supplier, directory, archive_no)
    end

    def history(supplier, directory, archive_no)
      @ledger.history(supplier, directory, archive_no)
    end

    def find_signoff(supplier, directory, archive_no, revision)
      @ledger.find_signoff(supplier, directory, archive_no, revision)
    end

    def freeze_report(report_id, **kwargs)
      @ledger.freeze_report(report_id, **kwargs)
    end
    alias_method :publish_report, :freeze_report

    def read_report(report_id)
      @ledger.read_report(report_id)
    end

    def verify_report(report_id, expected)
      @ledger.verify_report(report_id, expected)
    end

    def revoke_report(report_id)
      @ledger.revoke_report(report_id)
    end
    alias_method :cancel_report, :revoke_report

    def withdraw_revision(*args, **kwargs)
      @ledger.withdraw_revision(*args, **kwargs)
    end
    alias_method :withdraw, :withdraw_revision

    def garbage_collect!
      @ledger.garbage_collect!
    end
    alias_method :gc!, :garbage_collect!
  end
end

# Convenience top-level aliases for callers that prefer a flat namespace.
ArrivalLedger = FtpArrivalLedger::Ledger unless defined?(ArrivalLedger)
FtpLedger = FtpArrivalLedger::Ledger unless defined?(FtpLedger)
ArrivalGateway = FtpArrivalLedger::FtpGateway unless defined?(ArrivalGateway)
FtpArrivalGateway = FtpArrivalLedger::FtpGateway unless defined?(FtpArrivalGateway)
ArrivalService = FtpArrivalLedger::Service unless defined?(ArrivalService)
FtpArrivalService = FtpArrivalLedger::Service unless defined?(FtpArrivalService)
