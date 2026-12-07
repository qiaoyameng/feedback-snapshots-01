# frozen_string_literal: true

require_relative "../../ftp_arrival_ledger"

module Net
  class FTP
    # Domain ledger entry point for the FTP arrival book.
    ArrivalLedger = FtpArrivalLedger::Ledger
    ArrivalGateway = FtpArrivalLedger::FtpGateway
    ArrivalService = FtpArrivalLedger::Service
    ArrivalContentStore = FtpArrivalLedger::ContentStore
  end
end
