import copy,json,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import dietary_only_policy as policy
from scripts import subexposure_policy as hierarchy
from scripts import monthly_evidence_update as monthly
from scripts import dual_screening
import app
ROOT=Path(__file__).resolve().parents[1]

class DietaryOnlyPolicyTests(unittest.TestCase):
    def test_approved_scope_and_isolated_nutrients_remain_distinct(self):
        for name in ['Dairy','Eggs','Garlic','Soy','Tomato','Artichoke extract','DASH diet']:
            self.assertTrue(policy.is_dietary_only_exposure(name),name)
        for name in ['Curcumin','Berberine','Cannabidiol','Quercetin','Vitamin C','Oleic acid','Alcohol']:
            self.assertFalse(policy.is_dietary_only_exposure(name),name)

    def test_override_is_idempotent_and_preserves_raw_evidence_and_decisions(self):
        source={'exposure':'Garlic','final_status':'ELIGIBLE_NOT_POOLABLE','manual_poolable':False,
                'extraction':{'effect_size':.8,'total_n':1000,'exposure_measurement_type':'human_biospecimen',
                  'evidence':{'exposure_measurement':{'excerpt':'Measured in plasma','source':'abstract'}},
                  'additional_records':[{'effect_size':.7,'exposure_measurement_type':'unclear'}]}}
        original=copy.deepcopy(source);result=policy.apply_record(source)
        self.assertEqual(source,original);self.assertEqual(result,policy.apply_record(result))
        self.assertEqual(result['final_status'],'ELIGIBLE_NOT_POOLABLE');self.assertFalse(result['manual_poolable'])
        e=result['extraction'];self.assertEqual(e['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(e['exposure_measurement_type_original'],'human_biospecimen')
        self.assertEqual(e['evidence'],original['extraction']['evidence']);self.assertEqual(e['effect_size'],.8)
        self.assertEqual(e['additional_records'][0]['exposure_measurement_type'],'unclear')

    def test_inherited_botanical_view_does_not_relabel_nutrient_source(self):
        source={'PMID':'1','exposure_measurement_type':'human_biospecimen','Quality Score':'Fair','Sample Size':100}
        rows=hierarchy.project_rows({'Quercetin':[source]},'Garlic',{'Quercetin':['Garlic']},True)
        parent=[policy.apply_row(row,'Garlic') for row in rows]
        child=[policy.apply_row(row,'Quercetin') for row in hierarchy.project_rows({'Quercetin':[source]},'Quercetin',{},False)]
        self.assertEqual(parent[0]['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(child[0]['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(source['exposure_measurement_type'],'human_biospecimen')
        self.assertFalse(parent[0]['subexposure_pooling_selected'])

    def test_future_fair_row_preserves_classification_provenance(self):
        item={'exposure':'Garlic','pmid':'1','final_status':'ELIGIBLE_NOT_POOLABLE','jbi':{'grade':'Fair'},
              'extraction':{'exposure_measurement_type':'human_biospecimen','total_n':100}}
        original_row=monthly.study_row(item)
        row=monthly.study_row(policy.apply_record(item))
        self.assertEqual(row['Record ID'], original_row['Record ID'])
        self.assertEqual(row['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(row['exposure_measurement_type_original'],'human_biospecimen')
        self.assertEqual(row['Quality Score'],'Fair');self.assertFalse(row['policy_poolable'])
        self.assertIn('PROJECT EXPOSURE-MEASUREMENT RULE',dual_screening.SECOND_INSTRUCTIONS)
        self.assertIn('PROJECT EXPOSURE-MEASUREMENT RULE',dual_screening.FULL_TEXT_INSTRUCTIONS)

    def test_saved_effective_and_mode_rows_all_apply_by_displayed_exposure(self):
        checked=0
        for folder in ['Cached_results','ClaudeGemini_results','combined','Subexposure_results/yes','Subexposure_results/no']:
            for path in (ROOT/folder).glob('*/*_true_all.json'):
                packet=json.loads(path.read_text());exposure=packet.get('exposure') or path.parent.name
                if policy.is_dietary_only_exposure(exposure):
                    for row in packet.get('studies',[]):
                        self.assertEqual(row['exposure_measurement_type'],'dietary_intake',str(path))
                        self.assertTrue(row['exposure_measurement_overridden']);checked+=1
        self.assertGreater(checked,0)
        report=json.loads((ROOT/'outputs/dietary_only_2026-09-05/application_report.json').read_text())
        self.assertTrue(report['raw_sources_verified_unchanged']);self.assertTrue(report['non_measurement_fields_unchanged'])

    def test_measurement_overrides_old_display_names_only_when_supported(self):
        raw = {'exposure_measurement_type':'dietary_intake',
               'exposure_measurement_overridden':True,
               'exposure_measurement_type_original':'human_biospecimen',
               'exposure_measurement_original_fields':{'exposure_measurement_type':'human_biospecimen'}}
        result=policy.apply_row(raw,'Garlic')
        self.assertEqual(result['exposure_measurement_type'],'human_biospecimen')
        self.assertEqual(policy.apply_row(result,'Garlic'),result)
        self.assertEqual(raw['exposure_measurement_type'],'dietary_intake')

if __name__=='__main__':unittest.main()
