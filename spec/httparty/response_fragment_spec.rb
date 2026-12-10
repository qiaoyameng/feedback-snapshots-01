require File.expand_path(File.join(File.dirname(__FILE__), '../spec_helper'))

RSpec.describe HTTParty::ResponseFragment do
  it "access to fragment" do
    fragment = HTTParty::ResponseFragment.new("chunk", nil, nil)
    expect(fragment).to eq("chunk")
  end

  it "has access to delegators" do
    response = double(code: '200')
    connection = double
    fragment = HTTParty::ResponseFragment.new("chunk", response, connection)
    expect(fragment.code).to eq(200)
    expect(fragment.http_response).to eq response
    expect(fragment.connection).to eq connection
  end

  it "reports the address and media type of the hop that produced it" do
    response = double(code: '200', uri: URI('http://example.com/old'))
    allow(response).to receive(:[]).with('content-type').and_return('text/csv; charset=utf-8')
    fragment = HTTParty::ResponseFragment.new("chunk", response, nil)

    expect(fragment.uri.to_s).to eq('http://example.com/old')
    expect(fragment.url).to eq(fragment.uri)
    expect(fragment.media_type).to eq('text/csv')
  end
end
