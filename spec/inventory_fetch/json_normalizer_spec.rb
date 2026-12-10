require 'spec_helper'

RSpec.describe "HTTParty::Request::JSON_API_QUERY_STRING_NORMALIZER" do
  let(:normalizer) { HTTParty::Request::JSON_API_QUERY_STRING_NORMALIZER }

  it "keeps an empty array out of the request line" do
    expect(normalizer.call("date" => [])).to eq("")
  end

  it "still sends an explicit empty value" do
    expect(normalizer.call("date" => [""])).to eq("date=")
  end

  it "does not collapse an empty array into an empty value" do
    empty_array = normalizer.call("category" => ["a"], "date" => [])
    empty_value = normalizer.call("category" => ["a"], "date" => [""])

    expect(empty_array).not_to eq(empty_value)
  end

  it "keeps comma-joined values positional, including a trailing blank" do
    expect(normalizer.call("date" => ["x", ""])).to eq("date=x,")
  end
end
