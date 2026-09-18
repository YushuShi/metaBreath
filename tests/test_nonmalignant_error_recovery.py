"""No-network regression checks for explicit retry and incomplete coverage."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import dual_screening as engine
from scripts import recover_nonmalignant_errors as recovery
from scripts import run_nonmalignant_extension as campaign


class ErrorRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)/'run'
        self.destination = self.run/'recovery/continued'
        self.runtime = engine.TrackRuntime('chatgpt', None, engine.CHATGPT_FIRST_MODEL,
            engine.CHATGPT_SECOND_MODEL, engine.CHATGPT_FULL_TEXT_MODEL, 'responses')
        self.disease = 'Chronic obstructive pulmonary disease (COPD)'
        self.candidates = {'candidate_pmids': 2, 'candidate_contexts': 2, 'articles': [
            {'pmid': pmid, 'title': 'Diet and incident COPD', 'abstract': 'Cohort incidence study.',
             'mesh': ['Diet'], 'candidate_contexts': [{'exposure':'Tomato', 'cancer':self.disease, 'outcome':'Incidence'}]}
            for pmid in ('123', '124')]}
        self.expected = engine.expected_contexts(self.candidates)
        self.cid1, self.cid2 = sorted(self.expected)
        self.row = engine.validate_first({'results': [
            {'context_id':self.cid2, 'decision':'PASS', 'reason':'Potentially eligible incidence study.'}]},
            {self.cid2:self.expected[self.cid2]})[0]
        self.cost_patch = patch.object(engine, '_update_cost_report')
        self.cost_patch.start()
        self.addCleanup(self.cost_patch.stop)
        campaign.write(self.run/'campaign_manifest.json', {'campaign':campaign.RUN_NAME})
        campaign.write(self.run/'candidates.json', self.candidates)

    def partial(self):
        with patch.object(engine, '_validated_call', side_effect=[
                engine.ScreeningValidationError('Missing required context'), [self.row]]) as call:
            with self.assertRaises(engine.UnresolvedScreeningProblems):
                engine.run_first_track(self.run, self.candidates, self.runtime,
                                       batch_size=1, revisit_deferred=False)
        return call

    def test_one_pass_retains_success_and_logs_unresolved_without_revisit(self):
        call = self.partial()
        self.assertEqual(call.call_count, 2)
        progress = campaign.read(self.run/'chatgpt_first_screen_progress.json')
        self.assertEqual(engine.validate_first_stage_packet(self.candidates, progress,
                         self.runtime, progress=True), {self.cid2:self.row})
        ledger = campaign.read(self.run/'screening_problem_ledger.json')
        self.assertEqual(ledger['pending_count'], 1)
        self.assertEqual(ledger['pending'][0]['context_ids'], [self.cid1])
        self.assertFalse((self.run/'chatgpt_first_screen.json').exists())

    def test_partial_projection_preserves_source_rows_and_explicit_missing_coverage(self):
        self.partial()
        original = (self.run/'candidates.json').read_bytes()
        coverage = recovery.prepare_partial_r1(self.run, self.destination, engine, self.runtime)
        self.assertEqual(coverage['deferred_context_ids'], [self.cid1])
        self.assertFalse(coverage['campaign_complete'])
        self.assertFalse(coverage['publication_allowed'])
        packet = campaign.read(self.destination/'first_screen.json')
        self.assertEqual(packet['results'], [self.row])
        self.assertEqual(packet['pass'], 1)
        self.assertEqual(packet['fail'], 0)
        self.assertEqual(packet['usage'], engine.empty_usage(self.runtime.first_model))
        self.assertEqual((self.run/'candidates.json').read_bytes(), original)
        self.assertFalse((self.run/'first_screen.json').exists())
        self.assertEqual(recovery.verify_partial_r1(self.destination, engine, self.runtime), coverage)
        self.assertEqual(recovery.prepare_partial_r1(self.run, self.destination, engine, self.runtime), coverage)

    def test_unknown_missing_context_without_ledger_cannot_continue(self):
        self.partial()
        campaign.write(self.run/'screening_problem_ledger.json', {'pending': []})
        with self.assertRaisesRegex(RuntimeError, 'operational error ledger'):
            recovery.prepare_partial_r1(self.run, self.destination, engine, self.runtime)
        self.assertFalse((self.destination/'first_screen.json').exists())

    def test_partial_continuation_cannot_publish_as_final_campaign(self):
        campaign.write(self.destination/"coverage_manifest.json", {"publication_allowed": False})
        with self.assertRaisesRegex(RuntimeError, "cannot publish"):
            campaign.publish(self.destination, engine)

    def test_tampered_source_snapshot_blocks_resume(self):
        self.partial()
        recovery.prepare_partial_r1(self.run, self.destination, engine, self.runtime)
        campaign.write(self.destination/'source_snapshot/candidates.json', {'articles': []})
        with self.assertRaisesRegex(RuntimeError, 'source snapshot changed'):
            recovery.verify_partial_r1(self.destination, engine, self.runtime)

    def test_modified_evidence_even_with_new_packet_seal_is_rejected(self):
        self.partial()
        recovery.prepare_partial_r1(self.run, self.destination, engine, self.runtime)
        candidates = campaign.read(self.destination/'candidates.json')
        candidates['articles'][0]['abstract'] = 'Altered source evidence.'
        packet = campaign.read(self.destination/'first_screen.json')
        packet['input_digest'] = engine.first_input_digest(candidates, self.runtime.first_model)
        engine.seal_stage_packet(packet, stage='first', model=self.runtime.first_model,
            results=packet['results'], expected_context_ids=[self.cid2])
        campaign.write(self.destination/'candidates.json', candidates)
        campaign.write(self.destination/'first_screen.json', packet)
        campaign.write(self.destination/'chatgpt_first_screen.json', packet)
        with self.assertRaisesRegex(RuntimeError, 'candidate evidence'):
            recovery.verify_partial_r1(self.destination, engine, self.runtime)

    def test_native_retry_requests_only_missing_pmid_and_preserves_completed_row(self):
        self.partial()
        row1 = engine.validate_first({'results':[
            {'context_id':self.cid1, 'decision':'FAIL', 'reason':'Out of scope study.'}]},
            {self.cid1:self.expected[self.cid1]})[0]
        with patch.object(engine, '_validated_call', return_value=[row1]) as call:
            result = engine.run_first_track(self.run, self.candidates, self.runtime,
                                           batch_size=1, revisit_deferred=False)
        self.assertEqual(call.call_count, 1)
        prompt = call.call_args.args[3]
        self.assertIn(self.cid1, prompt)
        self.assertNotIn(self.cid2, prompt)
        self.assertEqual(next(r for r in result['results'] if r['context_id']==self.cid2), self.row)
        self.assertEqual(campaign.read(self.run/'screening_problem_ledger.json')['pending_count'], 0)

    def test_interrupted_retry_reuses_original_snapshot_and_whole_recovery_counts(self):
        self.partial()
        audit = self.run/'recovery'
        row1 = engine.validate_first({'results':[
            {'context_id':self.cid1, 'decision':'FAIL', 'reason':'Out of scope study.'}]},
            {self.cid1:self.expected[self.cid1]})[0]
        monthly = Mock()
        def finish_then_interrupt(*args, **kwargs):
            packet = engine.run_first_track(self.run, self.candidates, self.runtime,
                                           batch_size=1, revisit_deferred=False)
            campaign.write(self.run/'first_screen.json', packet)
            raise KeyboardInterrupt('Interrupted before recovery receipt was written')
        monthly.first_screen.side_effect = finish_then_interrupt
        with patch.object(engine, '_validated_call', return_value=[row1]):
            with self.assertRaises(KeyboardInterrupt):
                recovery.recover_r1(self.run, audit, monthly, engine, self.runtime)
        original_start = (audit/'retry_started.json').read_bytes()
        monthly.first_screen.side_effect = None
        monthly.first_screen.reset_mock()
        with patch.object(engine, '_validated_call', side_effect=AssertionError('No paid retry expected')):
            destination, receipt = recovery.recover_r1(self.run, audit, monthly, engine, self.runtime)
        self.assertEqual(destination, self.run)
        self.assertEqual(receipt['retry_contexts'], 1)
        self.assertEqual(receipt['resolved_contexts'], 1)
        self.assertEqual(receipt['remaining_contexts'], 0)
        self.assertEqual((audit/'retry_started.json').read_bytes(), original_start)
        monthly.first_screen.reset_mock()
        self.assertEqual(recovery.recover_r1(self.run, audit, monthly, engine, self.runtime), (destination, receipt))
        monthly.first_screen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
