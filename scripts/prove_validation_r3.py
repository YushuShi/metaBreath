"""Read-only source/request/raw-response proof for an independent R3 subset."""
import hashlib
from collections import defaultdict
from scripts.recover_validation_cache import contracted_prompt


def prove(review, directory, r2_rows):
    expected={cid:row for cid,row in r2_rows.items() if row.get('full_text_eligible')}
    records=[(path,review.load_json(path,{})) for path in sorted((directory/'model_response_cache/gemini_r3').glob('*.json'))]
    receipts=defaultdict(list)
    for receipt in review.load_json(directory/'gateway_receipts.json',{}).get('receipts',[]):
        receipts[receipt.get('receipt_id')].append(receipt)
    manifest=review.load_json(directory/'r3_source_manifest.json',{})
    variants,rejected={},[]
    schema=review.dual_screening.response_schema('full_text')
    for path,record in records:
        if record.get('validation_status')!='valid':continue
        ids=sorted(record.get('context_ids') or [])
        try:
            if not ids or not set(ids).issubset(expected):raise ValueError('R3 coverage differs from the R2 gate')
            unit={cid:expected[cid] for cid in ids}
            identities={(row['pmcid'],str(row['pmid'])) for row in unit.values()}
            if len(identities)!=1:raise ValueError('One R3 unit must cite one exact article')
            pmcid,pmid=next(iter(identities))
            minimum,_=review._genuine_short_minimum(directory,pmcid=pmcid,pmid=pmid)
            cached=review._load_cached_verified_pmc_text(directory,pmcid,pmid,minimum)
            if cached is None:raise ValueError('No verified local full article')
            text,receipt=cached
            source=review._canonical_source_manifest_entry(pmcid,pmid,text,receipt)
            if source!=manifest.get(pmcid):raise ValueError('R3 source proof differs')
            key=review._work_unit_key('gemini_r3',ids,source['sha256'])
            feedbacks={''}|{str(previous['validation_error']) for _,previous in records
                if previous.get('work_unit_key')==key and previous.get('validation_error')
                and int(previous.get('attempt') or 0)<int(record.get('attempt') or 0)}
            digests={review.stable_digest({'stage':'gemini_r3','model':review.GEMINI_R3_MODEL,'api_style':'chat_completions',
                'system':review.dual_screening.FULL_TEXT_SYSTEM,
                'input':contracted_prompt(review,review._r3_prompt(unit,text),feedback,schema_stage='full_text'),'schema':schema})
                for feedback in feedbacks}
            if record.get('work_unit_key')!=key or record.get('input_digest') not in digests:
                raise ValueError('R3 request is detached from exact current R2/source/prompt')
            matching=receipts.get(record.get('receipt_id'),[])
            if len(matching)!=1 or any(matching[0].get(field)!=record.get(field) for field in (
                'input_digest','output_sha256','context_ids','model_requested','model_reported','validation_status',
                'scientific_result_accepted','work_unit_key','attempt')):
                raise ValueError('R3 cache does not match an exact gateway receipt')
            if record.get('model_reported')!=review.GEMINI_R3_MODEL or record.get('scientific_result_accepted') is not True:
                raise ValueError('R3 response model/acceptance differs')
            output=record.get('output_text') or ''
            if hashlib.sha256(output.encode()).hexdigest()!=record.get('output_sha256'):
                raise ValueError('R3 raw output changed')
            rows=review._validate_r3_payload(review.dual_screening.json_from_text(output),unit,text=text,pmcid=pmcid)
            for row in rows:
                row.update(review._r3_source_binding(source),third_round_status='COMPLETED',third_round_model=review.GEMINI_R3_MODEL,
                    source_claude_r2_context_digest=review.stable_digest(expected[row['context_id']]))
            if rows!=record.get('validated_results'):raise ValueError('R3 canonical rows differ from raw response replay')
        except Exception as exc:
            rejected.append({'source_path':str(path),'context_ids':ids,'reason':review.safe_error(exc)});continue
        for row in rows:variants.setdefault(row['context_id'],{})[review.stable_digest(row)]=row
    return {'source_bound_result_digests':{cid:sorted(rows) for cid,rows in variants.items()},
        'scientific_variant_counts':{cid:len({review.stable_digest({k:v for k,v in row.items() if k!='reason'}) for row in rows.values()})
            for cid,rows in variants.items()},'rejected_records':rejected}
