# frozen_string_literal: true

require "digest"
require "fileutils"
require "securerandom"

module ArchiveIntake
  # Content-addressed storage for received files.
  #
  # Complete files are stored under their SHA-256, which makes a file received
  # on an earlier run reusable when a matching note arrives later. Partial
  # transfers are kept separately and are never addressable as evidence for a
  # note.
  class EvidenceStore
    attr_reader :root

    def initialize(root)
      @root = File.expand_path(root)
      FileUtils.mkdir_p(blob_dir)
      FileUtils.mkdir_p(partial_dir)
      FileUtils.mkdir_p(@root)
    end

    def self.digest(bytes)
      Digest::SHA256.hexdigest(bytes)
    end

    def blob_dir
      File.join(root, "blobs")
    end

    def partial_dir
      File.join(root, "partial")
    end

    def complete?(sha256)
      File.file?(blob_path(sha256))
    end

    def blob_path(sha256)
      File.join(blob_dir, sha256)
    end

    def read(sha256)
      File.binread(blob_path(sha256))
    end

    def stat(sha256)
      File.stat(blob_path(sha256))
    end

    def store_complete(bytes)
      sha256 = self.class.digest(bytes)
      path = blob_path(sha256)
      unless File.file?(path)
        write_atomic(path, bytes)
      end
      [sha256, path]
    end

    def store_partial(bytes, source: nil)
      sha256 = self.class.digest(bytes)
      stamp = Time.now.utc.strftime("%Y%m%dT%H%M%S")
      name = "#{sha256}-#{stamp}-#{SecureRandom.hex(4)}.part"
      path = File.join(partial_dir, name)
      write_atomic(path, bytes)
      [sha256, path]
    end

    def complete_digests
      Dir.children(blob_dir).select do |name|
        File.file?(File.join(blob_dir, name)) &&
          name.match?(/\A[0-9a-f]{64}\z/)
      end.sort
    end

    private

    def write_atomic(path, bytes)
      FileUtils.mkdir_p(File.dirname(path))
      temp = "#{path}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
      File.binwrite(temp, bytes)
      File.rename(temp, path)
    ensure
      File.unlink(temp) if temp && File.exist?(temp)
    end
  end
end
