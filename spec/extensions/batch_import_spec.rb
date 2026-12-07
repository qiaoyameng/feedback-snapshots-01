# frozen-string-literal: true
require_relative "spec_helper"

Sequel.extension :batch_import

begin
  require 'sqlite3'
  SQLITE_AVAILABLE = true
rescue LoadError
  SQLITE_AVAILABLE = false
end

describe "Sequel::BatchImport nightly device import scenario" do
  before do
    skip "sqlite3 not available" unless SQLITE_AVAILABLE
    @db = Sequel.sqlite
    @db.extension(:batch_import)
    @db.create_table!(:device_records) do
      primary_key :id
      Integer :source_row, :null=>false
      Integer :qty, :null=>false
      Integer :alarm, :default=>0
      String :note
      Integer :revision, :default=>1
      Integer :seq
      Integer :parent_source_row
      constraint(:qty_nonnegative, Sequel[:qty] >= 0)
      unique :source_row
    end
    @db.create_table!(:audits) do
      primary_key :id
      Integer :record_id, :null=>false
      Integer :record_seq, :null=>false
      unique :record_id
    end
    @db.run("CREATE TRIGGER device_records_seq AFTER INSERT ON device_records BEGIN UPDATE device_records SET seq = 100 + NEW.id WHERE id = NEW.id; END")
    @db.run("CREATE TRIGGER device_records_audit AFTER INSERT ON device_records WHEN NEW.parent_source_row IS NOT NULL BEGIN INSERT INTO audits(record_id, record_seq) SELECT NEW.id, seq FROM device_records WHERE source_row = NEW.parent_source_row; SELECT RAISE(ABORT, 'parent record or sequence missing') WHERE NOT EXISTS (SELECT 1 FROM audits WHERE record_id = NEW.id); END")
    @ds = @db[:device_records]
  end

  after do
    @db.disconnect if @db
  end

  def input_rows
    [
      {:source_row=>1, :qty=>10, :revision=>1},
      {:source_row=>2, :qty=>11, :revision=>1, :alarm=>nil},
      {:source_row=>3, :qty=>12, :revision=>1, :alarm=>1},
      {:source_row=>4, :qty=>13, :revision=>1},
      {:source_row=>5, :qty=>-1, :revision=>1},
      {:source_row=>6, :qty=>14, :revision=>1, :parent_source_row=>4}
    ]
  end

  it "preserves omitted and explicit NULL columns and returns real receipts" do
    receipts = @ds.batch_import(input_rows, :on_error=>:collect)

    receipts.length.must_equal 6
    receipts[0][:id].must_equal 1
    receipts[0][:seq].must_equal 101
    receipts[0][:alarm].must_equal 0
    receipts[1][:id].must_equal 2
    receipts[1][:seq].must_equal 102
    receipts[1][:alarm].must_be_nil
    receipts[2][:id].must_equal 3
    receipts[2][:seq].must_equal 103
    receipts[2][:alarm].must_equal 1
    receipts[3][:id].must_equal 4
    receipts[3][:seq].must_equal 104
    receipts[3][:note].must_be_nil
    receipts[4][:source_index].must_equal 4
    receipts[4][:error].must_be_kind_of(Sequel::CheckConstraintViolation)
    receipts[5][:id].must_equal 5
    receipts[5][:seq].must_equal 105

    @ds.where(:source_row=>4).first[:seq].must_equal receipts[3][:seq]
    @ds.where(:source_row=>6).get(:seq).must_equal receipts[5][:seq]
    @ds.count.must_equal 5
  end

  it "keeps confirmed rows committed when a later row fails" do
    @ds.batch_import(input_rows, :on_error=>:collect)
    @ds.where(:source_row=>4).first[:seq].must_equal 104
    @db[:audits].all.must_equal [{:id=>1, :record_id=>5, :record_seq=>104}]
  end

  it "reports the same source position for the rejected row across batch sizes" do
    [1, 2, 3, 6].each do |size|
      @ds.delete
      @db[:audits].delete
      receipts = @ds.batch_import(input_rows, :batch_size=>size, :on_error=>:collect)
      receipts.map{|r| r[:source_index]}.must_equal [0, 1, 2, 3, 4, 5]
      receipts[4][:error].must_be_kind_of(Sequel::CheckConstraintViolation)
      receipts[4][:sql].must_match(/VALUES \(5, -1, 1\)/)
      receipts[5][:id].must_equal @ds.where(:source_row=>6).get(:id)
      receipts[5][:seq].must_equal @ds.where(:source_row=>6).get(:seq)
    end
  end

  it "replays by source row and only updates the row with a higher revision" do
    @ds.batch_import(input_rows.first(4))
    single_id = @ds.insert(:source_row=>99, :qty=>99, :revision=>1)
    single_seq = @ds.where(:id=>single_id).get(:seq)

    replay = @ds.batch_import([
      {:source_row=>1, :qty=>100, :revision=>2},
      {:source_row=>2, :qty=>200, :revision=>1},
      {:source_row=>4, :qty=>300, :revision=>1},
      {:source_row=>7, :qty=>700, :revision=>1}
    ], :mode=>:replay, :match_columns=>:source_row, :revision_column=>:revision)

    replay.map{|r| r[:action]}.must_equal [:updated, :existing, :existing, :missing]
    replay[0][:seq].must_equal @ds.where(:source_row=>1).get(:seq)
    replay[0][:id].must_equal @ds.where(:source_row=>1).get(:id)
    replay[3][:source_index].must_equal 3
    @ds.where(:source_row=>2).get(:qty).must_equal 11
    @ds.where(:source_row=>4).get(:qty).must_equal 13
    @ds.where(:source_row=>1).get(:qty).must_equal 100
    @ds.where(:id=>single_id).get(:seq).must_equal single_seq
  end
end