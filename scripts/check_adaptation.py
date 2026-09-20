#!/usr/bin/env python3
"""Reproducible local Ollama diagnostics; never calls a paid/cloud model."""
from __future__ import annotations
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import adapt, analyze, morph
from app.config import settings
from app.db import get_db
from app.llm.base import LLMUnavailable
from app.llm.factory import close_provider, get_provider
from app.scoring import knobs

LEVELS = ['A1','A2','B1','B2','C1','C2']
CASES = [
    {'text':'гаять','context':'Бу гаять зур китап.','expected':'бик'},
    {'text':'күркәм','context':'Бу күркәм йорт.','expected':'матур'},
    {'text':'нәни','context':'Бу нәни бала.','expected':'кечкенә'},
    {'text':'бәндәләргә','context':'Бу бәндәләргә ярдәм кирәк.','expected':'кешеләргә'},
    {'text':'Бу гаять зур китап.','context':'','expected':'Бу бик зур китап.'},
    {'text':'Китапта урманнар, елгалар һәм кошлар турында язылган.','context':'','expectation':'safe_fallback'},
    {'text':'Мәктәптә укучылар өчен файдалы мәгълүмат әзерләнде.','context':'','expectation':'observe'},
]


def token_rows(analysis):
    return [{k:t.get(k) for k in ('surface','lemma','pos','level','simple','unknown')} for t in analysis['tokens']]


async def run_case(case, level, raw_probe):
    text,context=case['text'],case.get('context','')
    start=case.get('start')
    before=await asyncio.to_thread(analyze.analyze_text_apertium,text)
    state={'level':float(level),'rate_concrete':.5,'rate_gist':.5,'rate_grammar':.5}
    report={'source':text,'context':context,'tokens':token_rows(before),
            'dictionary_missing':sum(t.get('level') is None for t in before['tokens'])}
    if raw_probe:
        system,user,forbidden=adapt._prompt(text,before,knobs(state),'',context,selection=True,context_start=start)
        began=time.monotonic()
        try:
            raw=await get_provider().primary.complete(system,user,max_tokens=512,temperature=0,queue_timeout=45)
            candidate=adapt._selection_output(raw.strip(),text,context,start)
            valid,stage,message=await asyncio.to_thread(adapt.validate,text,candidate,forbidden,before,
                knobs(state)['lexical_threshold'],context=context,context_start=start)
            report['model_probe']={'raw_output':raw,'candidate':candidate,'validated':valid,'fail_stage':stage,
                'message':message,'seconds':round(time.monotonic()-began,3)}
        except LLMUnavailable as exc:
            report['model_probe']={'reason_code':exc.code,'message':exc.message,
                                   'seconds':round(time.monotonic()-began,3)}
    trace=[]
    began=time.monotonic()
    result=await adapt.adapt_text(text,state,context=context,selection=True,context_start=start,trace=trace)
    report.update({k:result.get(k) for k in ('text','validated','engine','reason_code','fail_stage','message','attempts')})
    report['seconds']=round(time.monotonic()-began,3)
    report['trace']=trace
    if 'expected' in case:
        report['check']='pass' if result['validated'] and result['text']==case['expected'] else 'fail'
    elif case.get('expectation')=='safe_fallback':
        report['check']='pass' if not result['validated'] and result['text']==text else 'review'
    else:
        report['check']='review'  # Automatic validation is not a native speaker's quality judgement.
    return report


async def run(args):
    # Override the process only. The application's .env and cloud keys remain untouched.
    local_model=settings.llm_model if settings.llm_provider=='ollama' else 'kitapbu-reader'
    settings.ai_token_active=False
    settings.llm_provider='ollama'
    settings.llm_base_url='http://127.0.0.1:11434'
    settings.llm_model=args.model or local_model
    settings.morph_provider='apertium'
    report={'provider':'ollama','model':settings.llm_model,'context_size':settings.ollama_num_ctx,
            'tokenizer_configured':bool(settings.ollama_tokenizer_path),'cases':[]}
    try:
        with get_db() as conn:
            report['lexicon_rows']=conn.execute('SELECT COUNT(*) FROM lexicon').fetchone()[0]
            report['approved_synonyms']=conn.execute("SELECT COUNT(*) FROM lexicon WHERE mapping_status='approved' AND mapping_relation='synonym'").fetchone()[0]
        report['ollama_healthy']=await get_provider().health()
        report['embeddings_ready']=await asyncio.to_thread(adapt.semantic_available)
        try:
            await asyncio.to_thread(morph.analyze_apertium,'Китап')
            report['apertium_ready']=True
        except morph.ApertiumUnavailableError:
            report['apertium_ready']=False
        print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
        if not all(report[k] for k in ('ollama_healthy','embeddings_ready','apertium_ready')):
            print('Infrastructure unavailable: check make health, Ollama model, Apertium, EMBEDDINGS_ENABLED and local LaBSE.')
            return report,2
        cases=CASES if args.suite else [{'text':args.text,'context':args.context,'start':args.start}]
        for case in cases:
            item=await run_case(case,LEVELS.index(args.level)+1,args.raw_probe)
            report['cases'].append(item)
            print(json.dumps(item,ensure_ascii=False,indent=2),flush=True)
        changed=sum(item['validated'] for item in report['cases'])
        print(f'Validated rewrites: {changed}/{len(cases)}; originals retained: {len(cases)-changed}.',flush=True)
        print('engine=dictionary means a local inflected synonym; engine=ollama means a validated model answer.')
        print('check=review requires human assessment, even when automated gates passed.')
        if args.suite:
            status=4 if any(x['check']=='fail' for x in report['cases']) else 0
        else:
            status=0 if report['cases'][0]['validated'] else 4
        return report,status
    finally:
        await close_provider()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--text',default='Бу гаять зур китап.')
    parser.add_argument('--context',default='')
    parser.add_argument('--start',type=int,help='Offset of selected fragment within context; needed for repeated words')
    parser.add_argument('--level',choices=LEVELS,default='A2')
    parser.add_argument('--model',help='Installed Ollama model name; default from local configuration')
    parser.add_argument('--suite',action='store_true',help='Run known words, inflection, a sentence and unreviewed probes')
    parser.add_argument('--raw-probe',action='store_true',help='Also call Ollama directly for EACH case with the exact application prompt')
    parser.add_argument('--json',type=Path,help='Write report with source text and raw outputs, mode 0600')
    args=parser.parse_args()
    if args.start is not None and (args.start<0 or args.context[args.start:args.start+len(args.text)] != args.text):
        parser.error('--start must point to --text inside --context')
    report,status=asyncio.run(run(args))
    if args.json:
        args.json.parent.mkdir(parents=True,exist_ok=True)
        with open(args.json,'w',encoding='utf-8',opener=lambda path,flags:os.open(path,flags,0o600)) as out:
            json.dump(report,out,ensure_ascii=False,indent=2)
        args.json.chmod(0o600)
    return status


if __name__=='__main__':
    raise SystemExit(main())
