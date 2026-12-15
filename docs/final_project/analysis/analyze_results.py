"""Read-only evidence analysis; writes derived results, never source audits."""
from pathlib import Path
import json,sqlite3,itertools
from decimal import Decimal
ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent

def execution(path):
    value=json.loads(path.read_text())
    return value,value.get('execution',value)

def diagnostics(value):
    found={}
    def visit(item):
        if isinstance(item,dict):
            if item.get('provider')=='openai' and item.get('request_id'):
                found[item['request_id']]=item
            for child in item.values():visit(child)
        elif isinstance(item,list):
            for child in item:visit(child)
    visit(value)
    return list(found.values())

def audit(path):
    raw,e=execution(path)
    result=e['executions'][0];d=result['decision'];r=result.get('revision');i=result.get('interpretation') or (r or {}).get('request',{}).get('original',{})
    explanation=d.get('explanation') or {}
    rows=diagnostics(raw)
    return dict(artifact=str(path.relative_to(ROOT)),arm=d['arm'],mode=e['request']['mode'],scenario=e['scenario'],status=e['status'],action=explanation.get('action'),quantity=explanation.get('proposed_quantity'),reason=explanation.get('primary_reason'),risk=d.get('risk',{}).get('status'),risk_violations=d.get('risk',{}).get('violations'),gate=d.get('gate',{}).get('status'),stop_reason=d.get('gate',{}).get('stop_reason'),policy=raw.get('policy_id','original'),response_contract=raw.get('response_contract'),model=e['request'].get('model'),critic=(r or {}).get('request',{}).get('critique',{}).get('review',{}).get('outcome'),critic_executed=bool((r or {}).get('request',{}).get('critique',{}).get('execution')),revision_count=(r or {}).get('audit',{}).get('revision_count',0),finding_status=i.get('finding',{}).get('status'),diagnosed_provider_calls=len(rows),input_tokens=sum(v.get('input_tokens') or 0 for v in rows),output_tokens=sum(v.get('output_tokens') or 0 for v in rows),recorded_call_seconds=sum(v.get('elapsed_ms') or 0 for v in rows)/1000,diagnostics=rows)

final=[audit(p) for p in sorted((ROOT/'docs/final_project/openai').glob('*.json'))]
earlier=[audit(p) for p in sorted((ROOT/'docs/final_project/evidence/openai').rglob('*.json'))]
controlled=[]
for p in sorted((OUT/'offline_controlled').glob('*.json')):
    if p.name.startswith('portfolio_'):continue
    raw,e=execution(p)
    controlled.append(dict(scenario=p.stem,actions={r['decision']['arm']:r['decision']['explanation']['action'] for r in e['executions']}))
N=len(controlled);arms=['E1','E2','E3','E4']
metrics={'scenarios':N,'runs':N*4,'unanimous':sum(len(set(r['actions'].values()))==1 for r in controlled),'coverage':{a:sum(r['actions'][a]!='ABSTAIN' for r in controlled) for a in arms},'pairwise_agreement':{a+'-'+b:sum(r['actions'][a]==r['actions'][b] for r in controlled) for a,b in itertools.combinations(arms,2)}}
historical=[];database={}
p=ROOT/'data/stock_radar.sqlite'
if p.exists():
 c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row;c.execute('pragma query_only=on')
 for t in ('stock_prices','financial_facts','sec_filings','research_supplemental_facts'):
  database[t]=c.execute('select count(*) from '+t).fetchone()[0]
 database['integrity']=[r[0] for r in c.execute('pragma integrity_check')];database['foreign_key_errors']=len(c.execute('pragma foreign_key_check').fetchall())
 database['price_identity']=dict(c.execute('select research_identity_status,count(*) from stock_prices group by research_identity_status').fetchall());database['research_pit']=dict(c.execute('select research_pit_status,count(*) from stock_prices group by research_pit_status').fetchall());database['canonical_pit']=dict(c.execute('select pit_status,count(*) from stock_prices group by pit_status').fetchall())
 for ticker in ('AAPL','AMZN','CAT','COST','JPM','MSFT','NEE','PG','SPY','UNH'):
  row=dict(c.execute('select ticker,count(*) as prices,min(session_date) as first_date,max(session_date) as last_date from stock_prices where ticker=?',(ticker,)).fetchone())
  for t,key in [('financial_facts','facts'),('research_supplemental_facts','shares'),('sec_filings','filings')]:row[key]=c.execute('select count(*) from '+t+' where '+('ticker' if t=='research_supplemental_facts' else 'research_ticker')+'=?',(ticker,)).fetchone()[0]
  row['prices_with_available_facts']=c.execute('select count(*) from stock_prices p where p.ticker=? and exists(select 1 from financial_facts f where f.research_ticker=p.ticker and f.research_security_id=p.research_security_id and f.research_available_at<=p.research_available_at and f.research_valid_from<=p.research_available_at and (f.research_valid_to is null or p.research_available_at<f.research_valid_to))',(ticker,)).fetchone()[0]
  historical.append(row)
 database['duplicate_ticker_dates']=c.execute('select count(*) from(select ticker,session_date from stock_prices group by ticker,session_date having count(*)>1)').fetchone()[0]
 c.close()
policy=json.loads((OUT/'policy_comparison/comparison.json').read_text()) if (OUT/'policy_comparison/comparison.json').exists() else None
result=dict(final_openai=final,earlier_openai=earlier,controlled=controlled,controlled_metrics=metrics,policy_metrics=policy['metrics'] if policy else None,database=database,historical=historical,synthetic_return=str(((Decimal('120')*Decimal('.99')-Decimal('100')*Decimal('1.01'))*10-2)/2000))
(OUT/'verified_results.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps(result,indent=2))
