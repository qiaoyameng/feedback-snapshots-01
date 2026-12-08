# frozen_string_literal: true

# GSB1109-PERSONAL-62921 干线试车双格式回归领域库。
#
# 身份原则（整套回归的基石）：
#   * 一个工序格位的稳定身份是“原签发坐标” uid = "<组 gid>/<格位 cell>"，
#     绝不使用界面显示号（"03" 与 "3" 是不同格位，"03" 还可能在两个组中重复）。
#   * 答案空白有三种互斥状态：
#       filled           —— 有实际值
#       registered_blank —— 已登记空格：源格式里显式存在空值（CF `V=` / JSON `"verdict": ""`）
#       missing          —— 原本没填的槽：源格式里根本没有该答案键
#     两者在界面上都渲染成空白，但回写重开后必须仍然是两种不同状态。

require "fileutils"
require_relative "commission/version"
require_relative "commission/constants"
require_relative "commission/model"
require_relative "commission/counter_form"
require_relative "commission/process_json"
require_relative "commission/schemas"
require_relative "commission/provenance"
require_relative "commission/receipt"
require_relative "commission/view"
require_relative "commission/correction"
require_relative "commission/patch_writer"
require_relative "commission/pipeline"
