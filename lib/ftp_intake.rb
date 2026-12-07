# frozen_string_literal: true

# FtpIntake：旧 FTP 入仓器向 Net::FTP MLSD 全量对账迁移的配套组件。
#
# 组成：
#   LegacyLedger    旧六字段账（站点/目录/文件名/最近接收号/现行内容/尾页记号）读写
#   PieceEnvelope   本机递增接收号来件的封装解析
#   EvidenceJournal 只追加证据流水（每次结论的依据）
#   Inventory       统一库存查询 + 完整性/新旧代次闸门
#   MlsdReconciler  真实 Net::FTP#mlsd 目录全量对账
#   NlstImporter    旧 NLST + 逐件 RETR 增量入口（回切后复用同一账本与断点）

require_relative "net/ftp"
require "digest"
require "json"
require "time"

require_relative "ftp_intake/constants"
require_relative "ftp_intake/legacy_ledger"
require_relative "ftp_intake/piece_envelope"
require_relative "ftp_intake/evidence_journal"
require_relative "ftp_intake/inventory"
require_relative "ftp_intake/mlsd_reconciler"
require_relative "ftp_intake/nlst_importer"
require_relative "ftp_intake/verification"
require_relative "ftp_intake/scenario_script"
require_relative "ftp_intake/scenario_runner"

module FtpIntake
  module_function

  # 打开一个核对工作目录：把种子老账复制为作业账本，挂接证据流水。
  def open_workspace(state_dir:, seed_ledger_path:)
    require "fileutils"
    FileUtils.mkdir_p(state_dir)
    ledger_path = File.join(state_dir, "ledger.tsv")
    FileUtils.cp(seed_ledger_path, ledger_path)
    FileUtils.cp(seed_ledger_path, File.join(state_dir, "seed_ledger.tsv"))

    ledger = LegacyLedger.load(ledger_path)
    journal = EvidenceJournal.new(File.join(state_dir, "evidence.jsonl"))
    Inventory.new(
      ledger: ledger,
      journal: journal,
      ledger_source: File.basename(seed_ledger_path),
      ledger_path: ledger_path
    )
  end
end
