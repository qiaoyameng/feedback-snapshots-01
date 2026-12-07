# frozen_string_literal: true

module FtpIntake
  class PieceFormatError < StandardError; end

  # 本机来件的封装文本。每一件来件都带递增接收号和尾页记号（续传断点），
  # 分隔线之后是该件的现行内容。旧入仓器逐件 RETR 读到完整内容后才解析改账。
  #
  #   INTAKE-PIECE/1
  #   recv: 22
  #   tail: TAILPAGE-AX-22
  #   ---
  #   正文……
  class PieceEnvelope
    HEADER = "INTAKE-PIECE/1"
    SEPARATOR = "---"

    attr_reader :recv_no, :tail_mark, :body

    def initialize(recv_no:, tail_mark:, body:)
      @recv_no = recv_no.to_i
      @tail_mark = tail_mark.to_s
      @body = body.to_s
    end

    def self.parse(text)
      text = text.to_s
      unless text.start_with?(HEADER)
        raise PieceFormatError, "来件缺少 #{HEADER} 头"
      end

      head, separator, body = text.partition("\n#{SEPARATOR}\n")
      if separator.empty?
        head, separator, body = text.partition("\r\n#{SEPARATOR}\r\n")
      end
      if separator.empty?
        raise PieceFormatError, "来件缺少头部与正文之间的 #{SEPARATOR} 分隔线"
      end

      headers = {}
      head.each_line do |raw_line|
        line = raw_line.chomp
        next if line == HEADER || line.empty?
        key, _, value = line.partition(":")
        headers[key.strip.downcase] = value.strip
      end

      recv_text = headers["recv"].to_s
      recv =
        begin
          Integer(recv_text, 10)
        rescue ArgumentError
          raise PieceFormatError, "来件接收号非法：#{recv_text.inspect}"
        end
      tail_mark = headers["tail"].to_s
      if tail_mark.empty?
        raise PieceFormatError, "来件缺少尾页记号（tail）"
      end

      new(recv_no: recv, tail_mark: tail_mark, body: body.delete_suffix("\n"))
    end

    def self.build(recv_no:, tail_mark:, body:)
      "#{HEADER}\nrecv: #{recv_no}\ntail: #{tail_mark}\n#{SEPARATOR}\n#{body}\n"
    end
  end
end
