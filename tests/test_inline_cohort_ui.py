"""The cohort rule is visible without exposing an opt-out from duplicate prevention."""
from html.parser import HTMLParser

import app


class Controls(HTMLParser):
    def __init__(self,html):
        super().__init__();self.controls={};self.labels=set();self.ids=set();self.active=None;self.options={};self.divs=[];self.containers={};self.forms=[];self.form_stack=[];self.nested_forms=False;self.option_text={};self.option_active=False;self.label_active=None;self.label_text={};self.feed(html)
    def handle_starttag(self,tag,items):
        attrs=dict(items)
        if tag in {'div','form'}:self.divs.append(set(attrs.get('class','').split()))
        if tag=='form':
            if self.form_stack:self.nested_forms=True
            form={'attrs':attrs,'controls':[]};self.forms.append(form);self.form_stack.append(form)
        if tag in {'select','input','button'} and self.form_stack:self.form_stack[-1]['controls'].append({'tag':tag,**attrs})
        if tag in {'select','input','button'} and attrs.get('id'):
            self.containers[attrs['id']]=set().union(*self.divs) if self.divs else set()
        if attrs.get('id'):self.ids.add(attrs['id'])
        if tag=='label':
            self.labels.add(attrs.get('for'));self.label_active=attrs.get('for');self.label_text[self.label_active]=''
        if tag=='select':
            self.active=attrs.get('id');self.controls[self.active]=attrs;self.options[self.active]=[];self.option_text[self.active]=[]
        elif tag=='option' and self.active:
            self.options[self.active].append(attrs);self.option_text[self.active].append('');self.option_active=True
    def handle_endtag(self,tag):
        if tag=='select':self.active=None
        if tag in {'div','form'} and self.divs:self.divs.pop()
        if tag=='form' and self.form_stack:self.form_stack.pop()
        if tag=='option':self.option_active=False
        if tag=='label':self.label_active=None
    def handle_data(self,data):
        if self.option_active and self.active:self.option_text[self.active][-1]+=data
        if self.label_active:self.label_text[self.label_active]+=data


def test_extracted_evidence_control_is_inside_the_studies_section():
    response=app.app.test_client().get('/',follow_redirects=True)
    assert response.status_code==200
    html=response.get_data(as_text=True);controls=Controls(html)
    key='evidence-cohort-policy'
    assert key in controls.ids
    assert 'evidence-keep-latest-cohort' not in controls.controls
    assert 'settings-keep-latest-cohort' not in controls.controls
    assert html.index('Extracted Studies') < html.index('id="'+key+'"') < html.index('id="studies-table"')
    assert html.count('id="'+key+'"')==1
    for control in ['filter-timing','filter-min-cases','filter-quality','filter-measure','filter-exposure-type']:
        assert 'evidence-filters' in controls.containers[control]
    for action in ['select-all-btn','deselect-all-btn','update-btn','export-studies-btn']:
        assert 'evidence-filter-actions' in controls.containers[action]
        assert 'evidence-filters' not in controls.containers[action]


def test_summary_cannot_pool_earlier_duplicates_from_bookmarks():
    client=app.app.test_client()
    for mode in ['yes','no']:
        response=client.get('/summary?latest_cohort='+mode+'&include_subexposures=no&lang=en&source=combined',follow_redirects=True)
        assert response.status_code==200
        html=response.get_data(as_text=True)
        controls=Controls(html)
        assert 'summary-latest-cohort' not in controls.controls
        assert 'Latest eligible publication only for each identified cohort.' in html
        assert not controls.nested_forms
        disease_form=next(form for form in controls.forms if any(control.get('id')=='summary-scope' for control in form['controls']))
        hidden={control.get('name'):control.get('value') for control in disease_form['controls'] if control.get('type')=='hidden'}
        assert hidden['include_subexposures']=='no'
        assert hidden['lang']=='en'
        assert hidden['latest_cohort']=='yes'
    with app.app.test_request_context('/summary?keep_latest_cohort=false'):
        assert app.latest_cohort_mode() is True
