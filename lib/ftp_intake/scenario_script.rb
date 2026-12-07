# frozen_string_literal: true

module FtpIntake
  # 第 21/22/23 组与回切阶段的固定脚本数据。
  # 真实 socket 服务器（script/support/scripted_ftp_server.rb）与
  # 无 socket 的进程内假 FTP（script/intake_unit_check.rb）共用同一份
  # 数据与顺序，保证两条核对路径验证的是同一个场景。
  module ScenarioScript
    SITE = FtpIntake::SCENARIO_SITE

    R22_BODY = "A/x 现行内容：第22组老增量读到的新件（接收号22，取代旧账 recv10）"
    R24_BODY = "B/x 现行内容：切回 NLST 后读到的新件（接收号24，恢复 B/x）"
    R20_BODY = "B/x 旧内容：迟到的增量旧件（接收号20，早于第23组代次23）"

    # 第21组 A 的完整 MLSD：没有 x，但有一本账上没有的 y。
    MLSD_A_LINES = [
      "Type=file;Size=42;Modify=20261130090000;Perm=r; y",
      "Type=cdir;Unique=FC00A;Modify=20261130090000;Perm=flcdmpe; ."
    ].freeze

    # 第21组 B 的 MLSD 在结束前失败时，数据连接上先送出的部分行。
    B_PARTIAL_LINES = [
      "Type=file;Size=7;Modify=20261208010000;Perm=r; z"
    ].freeze

    EXPECTED_DATA_COMMANDS = [
      "MLSD A", "MLSD B",
      "NLST A", "RETR A/x",
      "MLSD A", "MLSD B",
      "NLST B", "RETR B/x",
      "NLST B", "RETR B/x"
    ].freeze

    def self.piece_bytes(recv_no:, tail_mark:, body:)
      PieceEnvelope.build(recv_no: recv_no, tail_mark: tail_mark, body: body)
    end

    # 按实际请求顺序排列的 10 个数据交换规格。
    # kind: :mlsd / :nlst / :retr；abort=true 模拟清单中途失败。
    def self.exchange_specs
      [
        { kind: :mlsd, arg: "A", lines: MLSD_A_LINES },
        { kind: :mlsd, arg: "B", abort: true, partial_lines: B_PARTIAL_LINES },
        { kind: :nlst, arg: "A", lines: ["x"] },
        { kind: :retr, arg: "A/x",
          bytes: piece_bytes(recv_no: 22, tail_mark: "TAILPAGE-AX-22", body: R22_BODY) },
        { kind: :mlsd, arg: "A", lines: MLSD_A_LINES },
        { kind: :mlsd, arg: "B", lines: [] },
        { kind: :nlst, arg: "B", lines: ["x"] },
        { kind: :retr, arg: "B/x",
          bytes: piece_bytes(recv_no: 24, tail_mark: "TAILPAGE-BX-24", body: R24_BODY) },
        { kind: :nlst, arg: "B", lines: ["x"] },
        { kind: :retr, arg: "B/x",
          bytes: piece_bytes(recv_no: 20, tail_mark: "TAILPAGE-BX-20-LATE", body: R20_BODY) }
      ]
    end
  end
end
