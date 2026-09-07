import unittest
from html.parser import HTMLParser
import app
from effect_measure import disease_incidence_catalog

class Options(HTMLParser):
    def __init__(self):
        super().__init__();self.options=[];self.current=None
    def handle_starttag(self,tag,attrs):
        if tag=='option':self.current={'attrs':dict(attrs),'text':''};self.options.append(self.current)
    def handle_data(self,data):
        if self.current is not None:self.current['text']+=data
    def handle_endtag(self,tag):
        if tag=='option':self.current=None

class DiseaseScopeIndentTests(unittest.TestCase):
    def test_indents_both_selectors_without_changing_scope_identity(self):
        scopes=app.get_scope_config()
        self.assertEqual([row['disease'] for row in scopes.values()],
            [row['canonical_name'] for row in disease_incidence_catalog()])
        self.assertEqual(scopes['non_small_cell_lung_cancer']['hierarchy_depth'],1)
        self.assertEqual(scopes['lung_adenocarcinoma']['hierarchy_depth'],2)
        self.assertEqual(scopes['small_cell_lung_cancer']['hierarchy_depth'],1)
        self.assertEqual(scopes['laryngeal_cancer']['hierarchy_depth'],0)
        client=app.app.test_client()
        for path in ('/','/summary'):
            response=client.get(path);self.assertEqual(response.status_code,200)
            parsed=Options();parsed.feed(response.get_data(as_text=True))
            rows=[row for row in parsed.options if 'data-hierarchy-depth' in row['attrs']]
            self.assertEqual(len(rows),len(scopes))
            for row,scope in zip(rows,scopes.values()):
                self.assertEqual(row['text'],'\u00a0\u00a0'*scope['hierarchy_depth']+scope['label'])
                self.assertEqual(row['attrs']['data-parent-key'],scope['parent_key'] or '')

if __name__=='__main__':unittest.main()
