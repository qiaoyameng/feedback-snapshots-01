# frozen_string_literal: true

require 'json'
require 'inventory_fetch'

module InventoryFetch
  # Orchestrates one batch end to end: plan, execute against a replay source
  # directory or live vendor, append receipts to history, repair groups a
  # response failed to report, and answer item provenance queries.
  class Runner
    attr_reader :manifest, :store

    def initialize(manifest, store:, mode:, recorder: nil)
      @manifest = manifest
      @store = store
      @mode = mode
      @recorder = recorder
      @sources = {}
      @writers = {}
    end

    def run_batch(batch_id)
      batch = manifest.batch(batch_id)
      raise ArgumentError, "unknown batch #{batch_id.inspect}" unless batch

      history = receipts_for(batch)
      plan = Planner.new(manifest, receipts: history).plan(batch_id)
      executed = plan.requests.map do |request|
        receipt = execute(batch, request.vendor, request.unit.requirements)
        describe(receipt)
      end

      # Coverage is measured from the responses that came back, not from what
      # the plan expected. A vendor can silently omit a group it was asked
      # for, and that is what must trigger a repair.
      before = coverage_report(batch_id, receipts_for(batch))
      repairs = repair_incomplete(batch, before, remaining_budget(plan))
      final = coverage_report(batch_id, receipts_for(batch))

      {
        'batch' => batch_id,
        'mode' => @mode,
        'budget' => plan.budget,
        'planned' => plan.to_h,
        'executed' => executed,
        'repairs' => repairs,
        'coverage_before_repair' => before,
        'coverage' => final,
        'complete' => final['incomplete'].empty?,
        'budget_used' => plan.cost + repairs.length
      }
    end

    def execute(batch, vendor, requirements, repair_for: nil, replay_of: nil)
      transport = Transport.new(&responder_for(vendor))
      execution = Execution.new(
        vendor: vendor,
        base_uri: manifest.base_uri(vendor),
        path: manifest.items_path(vendor),
        transport: transport,
        normalizer: manifest.normalizer(vendor)
      )
      receipt = execution.call(requirements, batch: batch['id'], repair_for: repair_for, replay_of: replay_of)
      if receipt.requirement_ids.length > requirements.length
        raise ArgumentError, 'a receipt may not claim more requirements than were sent'
      end
      store.append(receipt)
      receipt
    end

    def describe(receipt)
      {
        'vendor' => receipt.vendor,
        'requirement_ids' => receipt.requirement_ids,
        'condition_ids' => receipt.condition_ids,
        'query' => receipt.query,
        'sent_path' => receipt.path,
        'source' => "#{manifest.source_dir(receipt.vendor)}#{receipt.path}",
        'response_code' => receipt.response_code,
        'body_sha256' => receipt.body_sha256,
        'receipt_key' => receipt.key,
        'repair_for' => receipt.repair_for
      }
    end

    # Redo only the groups a response failed to report, one receipt per group,
    # stamped +repair_for+. Originals stay in history untouched; the other
    # requests are not repeated.
    def repair_incomplete(batch, coverage, budget_left)
      repairs = []
      coverage['incomplete'].each do |entry|
        entry['missing_groups'].each do |group|
          break if budget_left && repairs.length >= budget_left

          requirement = requirement_for_group(entry['requirement_id'], group)
          receipt = execute(batch, requirement.vendor, [requirement], repair_for: [requirement.id])
          repairs << {
            'group' => group,
            'requirement_id' => requirement.id,
            'vendor' => requirement.vendor,
            'sent_path' => receipt.path,
            'receipt_key' => receipt.key,
            'replay_of' => receipt.replay_of
          }
        end
      end
      repairs
    end

    # Repairs consume access slots too. A batch never silently exceeds its
    # budget; anything left over is reported as incomplete.
    def remaining_budget(plan)
      return nil if plan.budget.nil?

      [plan.budget - plan.cost, 0].max
    end

    # Answers "which conditions does this SKU belong to" by matching the
    # parameters and values actually sent against the receipts that reported
    # the SKU.
    def item_conditions(sku)
      hits = store.all.filter_map do |receipt|
        next unless receipt.item_ids.include?(sku.to_s)

        {
          'receipt_key' => receipt.key,
          'vendor' => receipt.vendor,
          'query' => receipt.query,
          'sent_path' => receipt.path,
          'sent_params' => receipt.params.map(&:to_h),
          'requirement_ids' => receipt.requirement_ids,
          'condition_ids' => receipt.condition_ids,
          'repair_for' => receipt.repair_for,
          'replay_of' => receipt.replay_of
        }
      end
      {
        'sku' => sku.to_s,
        'conditions' => hits.flat_map { |hit| hit['condition_ids'] }.uniq.sort,
        'receipts' => hits
      }
    end

    def coverage_report(batch_id, receipts)
      requirements = manifest.requirements_for_batch(batch_id)
      set = CoverageSet.new(receipts)
      complete = []
      incomplete = []
      requirements.each do |requirement|
        result = set.evaluate(requirement)
        item = {
          'requirement_id' => requirement.id,
          'condition_id' => requirement.condition_id,
          'groups' => requirement.groups,
          'missing_groups' => result.missing_groups,
          'reasons' => result.reasons
        }
        (result.covered? ? complete : incomplete) << item
      end
      { 'complete' => complete, 'incomplete' => incomplete }
    end

    # The stale-cache answer: which requirements a prior receipt already
    # proves (its usable scope), which ones this batch still has to request
    # (the minimum), and the requests that would supply them.
    def scope_report(batch_id)
      batch = manifest.batch(batch_id)
      raise ArgumentError, "unknown batch #{batch_id.inspect}" unless batch

      history = receipts_for(batch)
      requirements = manifest.requirements_for_batch(batch_id)
      set = CoverageSet.new(history)
      covered = []
      missing = []
      requirements.each do |requirement|
        result = set.evaluate(requirement)
        row = {
          'requirement_id' => requirement.id,
          'condition_id' => requirement.condition_id,
          'groups' => requirement.groups,
          'missing_groups' => result.missing_groups,
          'proven_groups' => result.proven,
          'reasons' => result.reasons
        }
        (result.covered? ? covered : missing) << row
      end
      plan = Planner.new(manifest, receipts: history).plan(batch_id)
      {
        'batch' => batch_id,
        'budget' => plan.budget,
        'usable_from_existing' => covered,
        'still_missing' => missing,
        'minimum_requests_this_round' => plan.requests.map(&:to_h),
        'minimum_request_count' => plan.cost,
        'complete_after_this_round' => plan.complete?
      }
    end

    # A batch sees its own history plus the prior rounds it explicitly carries
    # over. Receipts from a sibling batch never leak in: that would silently
    # hand one batch coverage paid for by another batch's slots.
    def receipts_for(batch)
      carried = Array(batch['carry_over_keys']).map(&:to_s)
      store.all.select do |receipt|
        receipt.batch.to_s == batch['id'].to_s || carried.include?(receipt.key.to_s)
      end
    end

    private

    def responder_for(vendor)
      case @mode
      when 'replay'
        source(vendor).responder
      when 'live'
        LiveTransport.new
      when 'record'
        raise ArgumentError, 'record mode needs a recorder callable' unless @recorder

        recorder = @recorder
        lambda do |raw|
          payload = recorder.call(vendor, raw.path)
          body = JSON.generate(payload)
          response = Net::HTTPOK.new('1.1', '200', 'OK')
          response['content-type'] = 'application/json'
          response.instance_variable_set(:@body, body)
          response.instance_variable_set(:@read, true)
          response
        end
      else
        raise ArgumentError, "unknown mode #{@mode.inspect}"
      end
    end

    def source(vendor)
      @sources[vendor] ||= SourceDir.new(manifest.source_dir(vendor))
    end

    def requirement_for_group(requirement_id, group)
      requirement = manifest.all_requirements.find { |item| item.id == requirement_id.to_s }
      raise ArgumentError, "no requirement #{requirement_id.inspect}" unless requirement
      raise ArgumentError, "#{requirement.id} does not own group #{group.inspect}" unless requirement.groups.include?(group)

      requirement
    end
  end
end
