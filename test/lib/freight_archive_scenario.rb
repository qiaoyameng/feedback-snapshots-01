# frozen_string_literal: true

require "json"
require "digest"
require "net/ftp"

# Shared "two-level tiny directory" freight scenario used by the archive
# tests and by the scripted real-FTP scenario server.
#
# Tree (level 1 = quarter, level 2 = partition):
#
#   /archive                              # 总目录 (top-level catalog)
#     freight-catalog.json                # verified partition manifest
#     2026Q1/                            # quarter level
#       east/        MLSD, real version east-real-v7, freight.csv
#       west/        MLSD but phase 1 list omits summary.csv (partial 226)
#       legacy/      MLSD unsupported -> NLST only
#       empty/       MLSD, zero entries
#       north/       present in listing but CWD fails in phase 1
#     east-alias -> /archive/2026Q1/east # alias route to the same partition
#
# Same-named data: every non-empty partition ships `freight.csv` with
# distinct contents, so local layout must stay partition-scoped.
module FreightArchiveScenario
  ROOT = "/archive"
  QUARTER = "2026Q1"
  QUARTER_PATH = "#{ROOT}/#{QUARTER}"

  EAST = "#{QUARTER_PATH}/east"
  WEST = "#{QUARTER_PATH}/west"
  LEGACY = "#{QUARTER_PATH}/legacy"
  EMPTY = "#{QUARTER_PATH}/empty"
  NORTH = "#{QUARTER_PATH}/north"
  EAST_ALIAS = "#{ROOT}/east-alias"

  EAST_VERSION = "east-real-v7"
  WEST_VERSION = "west-real-r1"
  LEGACY_VERSION = "legacy-real-r1"
  NORTH_VERSION = "north-real-r1"

  EAST_FREIGHT = "EAST freight rows for 2026Q1 partition east\n" * 3
  WEST_FREIGHT = "WEST freight rows for 2026Q1 partition west\n" * 3
  WEST_SUMMARY = "WEST summary totals for 2026Q1: 42 containers\n"
  LEGACY_FREIGHT = "LEGACY old-site freight rows\n" * 2
  NORTH_FREIGHT = "NORTH restored partition freight\n" * 2

  ALIASES = { EAST_ALIAS => EAST }.freeze

  PARTITION_PATHS = {
    "2026Q1/east" => EAST,
    "2026Q1/west" => WEST,
    "2026Q1/legacy" => LEGACY,
    "2026Q1/empty" => EMPTY,
    "2026Q1/north" => NORTH
  }.freeze

  module_function

  def sha256(content)
    Digest::SHA256.hexdigest(content)
  end

  def file_spec(path, name)
    content = data_files["#{path}/#{name}"]
    { "name" => name, "size" => content.bytesize, "sha256" => sha256(content) }
  end

  def partition_spec(key, path, version, names)
    spec = {
      "key" => key,
      "quarter" => QUARTER,
      "partition" => key.split("/").last,
      "path" => path,
      "files" => names.map { |name| file_spec(path, name) }
    }
    spec["version"] = version if version
    spec
  end

  # The verified partition manifest served at the root.
  def catalog
    @catalog ||= {
      "root" => ROOT,
      "quarters" => [QUARTER],
      "partitions" => [
        partition_spec("2026Q1/east", EAST, EAST_VERSION,
                       ["VERSION", "freight.csv"]),
        partition_spec("2026Q1/west", WEST, WEST_VERSION,
                       ["VERSION", "freight.csv", "summary.csv"]),
        partition_spec("2026Q1/legacy", LEGACY, LEGACY_VERSION,
                       ["VERSION", "freight.csv"]),
        partition_spec("2026Q1/empty", EMPTY, nil, []),
        partition_spec("2026Q1/north", NORTH, NORTH_VERSION,
                       ["VERSION", "freight.csv"])
      ],
      "aliases" => [
        { "path" => EAST_ALIAS, "target" => EAST, "key" => "2026Q1/east" }
      ]
    }
  end

  def catalog_json
    JSON.pretty_generate(catalog)
  end

  # Data file virtual file system: absolute remote path => binary content.
  def data_files
    @data_files ||= {
      "#{EAST}/VERSION" => "#{EAST_VERSION}\n",
      "#{EAST}/freight.csv" => EAST_FREIGHT,
      "#{WEST}/VERSION" => "#{WEST_VERSION}\n",
      "#{WEST}/freight.csv" => WEST_FREIGHT,
      "#{WEST}/summary.csv" => WEST_SUMMARY,
      "#{LEGACY}/VERSION" => "#{LEGACY_VERSION}\n",
      "#{LEGACY}/freight.csv" => LEGACY_FREIGHT,
      "#{NORTH}/VERSION" => "#{NORTH_VERSION}\n",
      "#{NORTH}/freight.csv" => NORTH_FREIGHT
    }
  end

  # Full virtual file system including the root catalog manifest.
  def files
    @files ||= data_files.merge(
      "#{ROOT}/freight-catalog.json" => catalog_json
    )
  end

  # Virtual directories: path => { entries: [child names in order], mlsd: bool }
  def dirs
    @dirs ||= {
      ROOT => { entries: [QUARTER, "east-alias", "freight-catalog.json"],
                mlsd: true },
      QUARTER_PATH => {
        entries: %w[east west legacy empty north], mlsd: true
      },
      EAST_ALIAS => { entries: ["VERSION", "freight.csv"], mlsd: true },
      EAST => { entries: %w[VERSION freight.csv], mlsd: true },
      WEST => { entries: %w[VERSION freight.csv summary.csv], mlsd: true },
      LEGACY => { entries: %w[VERSION freight.csv], mlsd: false },
      EMPTY => { entries: [], mlsd: true },
      NORTH => { entries: %w[VERSION freight.csv], mlsd: true }
    }
  end

  # Names actually returned by a directory listing in the given phase.
  # phase 1: north directory is missing on entry; west list is truncated.
  def visible_names(dir, phase)
    spec = dirs[dir]
    return [] unless spec
    names = spec[:entries].dup
    names.delete("summary.csv") if dir == WEST && phase == 1
    names
  end

  def resolve_path(path, phase)
    return nil if path == NORTH && phase == 1
    return ALIASES[path] if ALIASES.key?(path)
    return path if dirs.key?(path)
    nil
  end
end

# Socket-free FTP client double implementing the Net::FTP return-value
# contract used by FreightArchive::Archiver.
class FreightArchiveFakeFtp
  attr_reader :phase, :downloads, :commands, :cwd

  def initialize(phase: 1)
    @phase = phase
    @cwd = "/"
    @downloads = []
    @commands = []
  end

  def login(*_args)
  end

  def close
  end

  def chdir(path)
    @commands << ["CWD", path]
    resolved = FreightArchiveScenario.resolve_path(path, @phase)
    if resolved.nil?
      raise Net::FTPPermError,
            "550 Failed to change directory to #{path}.\r\n"
    end
    @cwd = resolved
  end

  def pwd
    @commands << ["PWD", @cwd]
    @cwd
  end

  def mlsd(path = nil)
    dir = path ? FreightArchiveScenario.resolve_path(path, @phase) : @cwd
    @commands << ["MLSD", dir]
    spec = FreightArchiveScenario.dirs[dir]
    if spec.nil?
      raise Net::FTPPermError, "550 No such directory #{dir}.\r\n"
    end
    if spec[:mlsd] == false
      raise Net::FTPPermError, "500 MLSD command not understood.\r\n"
    end
    FreightArchiveScenario.visible_names(dir, @phase).map do |name|
      mlsx_entry(dir, name)
    end
  end

  def nlst(path = nil)
    dir = path ? FreightArchiveScenario.resolve_path(path, @phase) : @cwd
    @commands << ["NLST", dir]
    spec = FreightArchiveScenario.dirs[dir]
    return [] if spec.nil?
    FreightArchiveScenario.visible_names(dir, @phase)
  end

  def getbinaryfile(remote, local = nil, *_args, &_block)
    @commands << ["RETR", remote]
    @downloads << [remote, local]
    content = FreightArchiveScenario.files[remote]
    if content.nil?
      raise Net::FTPPermError, "550 Failed to open file #{remote}.\r\n"
    end
    if local.nil?
      return content.dup
    end
    File.binwrite(local, content)
    content
  end

  private

  def mlsx_entry(dir, name)
    child_path = "#{dir}/#{name}"
    if FreightArchiveScenario.dirs.key?(child_path)
      facts = { "type" => "dir", "perm" => "flcdmpe", "size" => 0,
                "modify" => "20261208000000" }
    else
      content = FreightArchiveScenario.files[child_path] || ""
      facts = { "type" => "file", "perm" => "r",
                "size" => content.bytesize,
                "modify" => "20261208000000" }
    end
    Net::FTP::MLSxEntry.new(facts, name)
  end
end
