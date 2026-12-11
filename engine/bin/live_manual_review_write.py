#!/usr/bin/env python3
"""Validated independent manual-review writer. Uses existing channel writer only.
Shared pipeline->write fence and shared durable journal block on-order/morning
until any partial/unknown manual outcome has recovered at frozen absolute P.

Successful listing POSTs are persisted as write_ok_keys and are never re-POSTed
on retry. Official readback of unwritten hold cells may be isolated as durable
anomalies; unverified prices are not applied to the ledger. Ctrip caliber is
unchanged (exact sell P or existing ~0.88P net-band).
"""
from __future__ import annotations
import argparse,hashlib,json,sys,time
from pathlib import Path
from datetime import datetime,date,timedelta,timezone
from lib.runtime_paths import reprice_logs,reprice_root,reprice_state,wechat_hook_enabled,weidian_publish_enabled
ROOT=reprice_root();STATE=reprice_state()
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
import pipeline_sync as sync
import order_monitor_readonly as mon
from lib.channel_writer import (
    MockTransport,
    build_targets,
    default_transport_factory,
    execute_writes,
    half,
    load_token,
    verify_official_readback,
)
from lib.chaotuan import CHAOTUAN_LISTING_IDS, is_chaotuan_id, skip_record
from lib.constants import MIN_STEP
from lib.llm_gate import validate
from lib.locks import WriteLock
from lib.protection import ProtectionStore,now_sh_dt,override_matches_cell,validate_manual_override
from lib.strategy_ledger import StrategyLedger
from lib.weidian_export import publish_weidian_final_from_ledger
from lib.write_recovery import (
    AdoptError,
    MerchantConfirmError,
    adopt_write_audit,
    anomaly_records,
    append_readback_anomalies,
    apply_merchant_backend_confirm,
    cells_for_ledger,
    classify_verify,
    confirm_listing_tails,
    load_merchant_backend_confirm,
    sha256_file,
    split_written_and_hold,
)


def _wechat_notify_safe(*, summary=None, live=False):
 if not wechat_hook_enabled():
  return
 try:
  import sys as _sys
  _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
  import hook_entry
  hook_entry.hook_manual_review_live(summary=summary, live=live)
 except Exception as e:
  try:
   import sys as _sys
   _sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wechat-notify"))
   import hook_entry
   hook_entry.record_hook_error("live_manual_review_write", e)
  except Exception:
   pass


def digest(obj):return hashlib.sha256(json.dumps(obj,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
def read(path):return json.loads(Path(path).read_text())
def key(c):return c['stay_date']+'|'+c['room_type']
def quote_key(c):return (c['channel_type'],str(c['listing_id']),c['stay_date'])

def fetch_quotes(start,end,transport=None, allow_missing_listing_ids=None):
 transport=transport or default_transport_factory(load_token());quotes=[];skipped=[]
 allow={str(x) for x in (allow_missing_listing_ids or [])} | {str(x) for x in CHAOTUAN_LISTING_IDS}
 for rt,targets in build_targets().items():
  for ch,lid,mode in targets:
   if is_chaotuan_id(lid):
    skipped.append(skip_record(rt,ch,lid,reason='known_chaotuan_skipped'))
    continue
   raw=transport('POST','/listings/calendar',{'start_date':start,'end_date':end,'listings':[{'channel_type':ch,'listing_id':lid}]})
   if raw.get('error_code')!=200:
    if str(lid) in allow:
     skipped.append({'room_type':rt,'channel_type':ch,'listing_id':str(lid),'error_code':raw.get('error_code'),'error_msg':raw.get('error_msg')})
     continue
    raise RuntimeError(f'calendar read failed:{rt}:{ch}:{raw.get("error_code")}')
   data=raw.get('data') or {};seq=(data.get('listings') or data.get('calendars') or data.get('days') or []) if isinstance(data,dict) else data
   if not seq and isinstance(data,dict) and 'listing_id' in data:seq=[data]
   for item in seq:
    days=item.get('days') or item.get('calendar') or item.get('dates') or ([item] if item.get('date') else [])
    for d in days:
     if start<=str(d.get('date'))<=end:quotes.append({'room_type':rt,'channel_type':ch,'listing_id':str(lid),'stay_date':d['date'],'price':d.get('price')})
 fetch_quotes.last_skipped=skipped
 return quotes

def inventory_now(start,end):
 mon.load_token()
 try:
  pmap=mon.load_room_type_map();ids=mon.load_all_property_ids();av=mon.fetch_avail(ids,start,end);result={};d=date.fromisoformat(start)
  while d<=date.fromisoformat(end):
   ds=d.isoformat()
   for rt in set(pmap.values()):
    pids=[p for p,r in pmap.items() if r==rt];known=[(ds,p) in av for p in pids]
    result[ds+'|'+rt]=sum(av[(ds,p)] is True for p in pids) if all(known) else None
   d+=timedelta(days=1)
  return result
 finally:mon.wipe()

def ctrip_matches_sell_P(cv,P):
 """Ctrip official calendar vs sell P: exact or existing ~0.88P net-band."""
 return cv==P or abs(cv-P*0.88)<=max(3,P*0.03)

def meituan_listing_prices(quotes,c):
 return [q for q in quotes if key(q)==key(c) and q['channel_type']=='meituan_hotel' and q['price'] is not None]

def meituan_divergent(quotes,c):
 vals={float(q['price']) for q in meituan_listing_prices(quotes,c)}
 return len(vals)>1

def primary_prices(quotes,cells):
 """Resolve official live sell P from Meituan listings.

 If standard+super listings disagree, use the unique Meituan value that
 matches the official Ctrip ~0.88P net-band (same caliber as readback).
 Do not invent a price; refuse if still ambiguous. Writes still POST every
 Meituan listing to the decided target so a stale twin listing is aligned.
 """
 out={}
 for c in cells:
  mei=meituan_listing_prices(quotes,c)
  vals={float(q['price']) for q in mei}
  if not vals:raise RuntimeError('missing/ambiguous standard+super Meituan P:'+key(c))
  if len(vals)==1:
   v=vals.pop()
  else:
   ctrip=[float(q['price']) for q in quotes if key(q)==key(c) and q['channel_type']=='ctrip' and q['price'] is not None]
   matched=[v for v in vals if any(ctrip_matches_sell_P(cv,v) for cv in ctrip)]
   if len(set(matched))!=1:raise RuntimeError('missing/ambiguous standard+super Meituan P:'+key(c))
   v=matched[0]
  if v<=0 or v!=int(v):raise RuntimeError('invalid live P:'+key(c))
  out[key(c)]=int(v)
 return out

def verify(cells,quotes):
 """Official Hostex calendar vs intended sell/half P. Ctrip exact or ~0.88P band; unchanged caliber."""
 return verify_official_readback(cells, quotes)

def prepare(artifact,ledger,quotes,inventory,protection,authorization_source=None,allow_sold_out_price_update=False,sold_out_authorization_source=None):
 override=validate_manual_override(artifact,authorization_source)
 v=validate(artifact)
 if not v.ok or not v.write_allowed or not artifact.get('model_id') or artifact.get('trigger')!='manual_review':raise RuntimeError('invalid manual_review artifact:'+str(v.errors))
 cells=artifact['cells'];ids=[key(c) for c in cells]
 if len(ids)!=len(set(ids)):raise RuntimeError('duplicate cell')
 scope=artifact['review_scope'];start,end=scope['start_date'],scope['end_date']
 if start!=now_sh_dt().date().isoformat():raise RuntimeError('manual review must start today')
 if end<start:raise RuntimeError('invalid review_scope end_date')
 rts=set(build_targets());expected=set();d=date.fromisoformat(start)
 while d<=date.fromisoformat(end):
  expected.update(d.isoformat()+'|'+rt for rt in rts);d+=timedelta(days=1)
 if set(ids)!=expected:raise RuntimeError('full requested grid incomplete')
 live=primary_prices(quotes,cells);bases={};effective=[];to_write=[];decisions=[]
 for c in cells:
  k=key(c);cur=live[k];P=c['P_proposed'];previous=ledger.get(c['stay_date'],c['room_type'])
  if not isinstance(P,int) or isinstance(P,bool) or P<=0 or not c.get('reason'):raise RuntimeError('invalid LLM target or missing reason:'+k)
  if previous:
   if c.get('P_previous_target')!=previous['P_strategy']:raise RuntimeError('stale strategy baseline:'+k)
  else:
   b=c.get('base_initialization') or {}
   if c.get('P_previous_target')!=cur or b.get('P_live_observed')!=cur or not b.get('source') or not isinstance(b.get('P_base_llm'),int) or b['P_base_llm']<=0:raise RuntimeError('new date requires verified live baseline and attributed LLM base:'+k)
   bases[k]=b
  if c.get('P_live_observed')!=cur:raise RuntimeError('stale live baseline:'+k)
  if c['stay_date']==start and P<cur:raise RuntimeError('today markdown forbidden:'+k)
  if protection.active(c['stay_date'],c['room_type']) and P!=cur:
   if not override_matches_cell(override,c['stay_date'],c['room_type'],cur,P):
    raise RuntimeError('on_order protection cannot be overwritten:'+k)
  if override and P!=cur and not override_matches_cell(override,c['stay_date'],c['room_type'],cur,P):
   raise RuntimeError('override transaction may change only authorized cells:'+k)
  if k not in inventory or inventory[k] is None:raise RuntimeError('missing physical inventory:'+k)
  if inventory[k]<=0 and P!=cur:
   if not (allow_sold_out_price_update and sold_out_authorization_source):
    raise RuntimeError('sold-out cell cannot be changed:'+k)
  divergent=meituan_divergent(quotes,c)
  # Align diverged Meituan twin listings even when the resolved primary is
  # already at target or inside MIN_STEP; otherwise a stale twin stays wrong.
  write=(P!=cur and abs(P-cur)>=MIN_STEP) or divergent
  final=P if write else cur
  out={'stay_date':c['stay_date'],'room_type':c['room_type'],'P_proposed':final}
  effective.append(out)
  if write:to_write.append(out)
  if write and divergent and not (P!=cur and abs(P-cur)>=MIN_STEP):
   action_reason=('align diverged Meituan listings; '+c['reason']) if P==cur or abs(P-cur)<MIN_STEP else c['reason']
  elif P==cur or write:
   action_reason=c['reason']
  else:
   action_reason='MIN_STEP hold; '+c['reason']
  decisions.append({'stay_date':c['stay_date'],'room_type':c['room_type'],'P_before':cur,'P_llm_target':P,'P_effective':final,'action':'write' if write else 'hold','reason':action_reason,'physical_available':inventory[k],'meituan_divergent':divergent})
 plan={'to_write':to_write,'effective':effective,'bases':bases,'decisions':decisions,'scope':scope}
 if override:
  plan['user_authorized_protection_override']={'authorization_source':override['authorization_source'],'cells':override['cells']}
 if allow_sold_out_price_update and sold_out_authorization_source:
  plan['user_authorized_sold_out_price_update']={
   'authorization_source':sold_out_authorization_source,
   'cells':[{'stay_date':d['stay_date'],'room_type':d['room_type'],'P_before':d['P_before'],'P_after':d['P_effective'],'physical_available':d['physical_available']} for d in decisions if d['action']=='write' and d['physical_available']<=0]
  }
 return plan

def append_sold_out_audit(entry, path=None):
 global STATE
 STATE=reprice_state()
 path=Path(path) if path else STATE/'sold_out_price_update_audit.json'
 data={'version':1,'entries':[]}
 if path.is_file():
  data=json.loads(path.read_text(encoding='utf-8'))
  if not isinstance(data,dict) or not isinstance(data.get('entries'),list):
   raise RuntimeError('invalid sold-out price update audit')
 data['entries'].append(entry)
 data['updated_at']=entry.get('at')
 sync.atomic_write_json(path,data)


def append_override_audit(entry, path=None):
 global STATE
 STATE=reprice_state()
 path=Path(path) if path else STATE/'protection_override_audit.json'
 data={'version':1,'entries':[]}
 if path.is_file():
  data=json.loads(path.read_text(encoding='utf-8'))
  if not isinstance(data,dict) or not isinstance(data.get('entries'),list):
   raise RuntimeError('invalid protection override audit')
 data['entries'].append(entry)
 data['updated_at']=entry.get('at')
 sync.atomic_write_json(path,data)


def _persist_event(txpath, tx, did, **fields):
 ev = tx['events'][did]
 ev.update(fields)
 sync.atomic_write_json(txpath, tx)


def _adopt_from_path(path, plan, *, required_sha256=None, allow_partial=True, allow_reused=False):
 path = Path(path)
 if not path.is_file():
  raise AdoptError(f'write audit missing: {path}')
 digest_hex = sha256_file(path)
 obj = json.loads(path.read_text(encoding='utf-8'))
 rec = adopt_write_audit(
  obj,
  to_write=plan.get('to_write') or [],
  required_sha256=required_sha256,
  file_sha256=digest_hex,
  allow_partial=allow_partial,
  allow_reused=allow_reused,
 )
 rec['path'] = str(path)
 rec['adopted_at'] = sync.now_sh()
 return rec


def _seed_calendar_from_quotes(transport, quotes):
 if not isinstance(transport, MockTransport):
  return
 for q in quotes or []:
  if q.get('price') is None:
   continue
  transport.calendar[(q['channel_type'], q['stay_date'], str(q['listing_id']))] = float(q['price'])


def run(artifact, run_dir, owner, live=False, authorization_source=None,
        allow_sold_out_price_update=False, sold_out_authorization_source=None,
        transport=None, adopt_write_audit_path=None, require_audit_sha256=None,
        adopt_require_complete=False, merchant_backend_confirm=None):
 global STATE
 STATE=reprice_state();STATE.mkdir(parents=True,exist_ok=True)
 validate_manual_override(artifact,authorization_source)
 if allow_sold_out_price_update and not sold_out_authorization_source:raise RuntimeError('sold-out price update requires authorization source')
 if sold_out_authorization_source and not allow_sold_out_price_update:raise RuntimeError('sold-out authorization source requires --allow-sold-out-price-update')
 run_dir=Path(run_dir);run_dir.mkdir(parents=True,exist_ok=True);txpath=STATE/'on_order_transactions.json';did=artifact['decision_id'];event={'kind':'manual_review','decision_id':did,'scope':artifact.get('review_scope')}
 with sync.pipeline_lock():
  with WriteLock(STATE/'write.lock'):
   if not sync.cycle_check(owner).get('ok'):raise RuntimeError('valid own production cycle required')
   tx=sync.load_transactions_unlocked();prior=tx['events'].get(did)
   if tx.get('active') and tx['active']!=did:raise RuntimeError('another unfinished transaction must recover first')
   if prior:
    if prior.get('artifact')!=artifact or prior.get('event')!=event:raise RuntimeError('retry requires exact frozen artifact')
    if prior['status']=='done':
     cached=dict(prior['summary'])
     cached['cached_receipt']=True
     cached['new_posts']=0
     cached['posted_this_run']=False
     return cached
    plan=prior['plan']
   else:
    if digest(read(STATE/'strategy_ledger_v1.json'))!=artifact['input_ledger_digest']:raise RuntimeError('ledger changed since LLM inputs; rerun LLM')
    ledger=StrategyLedger(STATE/'strategy_ledger_v1.json').load();scope=artifact['review_scope'];snapshot=read(run_dir/'input/all_channel_quotes.json')['quotes'];fresh=fetch_quotes(scope['start_date'],scope['end_date'],transport=transport, allow_missing_listing_ids=[r.get('listing_id') for r in (merchant_backend_confirm or {}).get('exclude_hostex_listings') or [] if r.get('listing_id')])
    if {quote_key(q):q['price'] for q in fresh}!={quote_key(q):q['price'] for q in snapshot}:raise RuntimeError('live channel price changed; rerun LLM')
    inv=inventory_now(scope['start_date'],scope['end_date'])
    if any(inv.get(k)!=v for k,v in artifact['inventory_snapshot'].items()):raise RuntimeError('physical inventory changed; refresh and rerun LLM')
    plan=prepare(artifact,ledger,fresh,inv,ProtectionStore(STATE/'protection_windows.json').load(),authorization_source=authorization_source,allow_sold_out_price_update=allow_sold_out_price_update,sold_out_authorization_source=sold_out_authorization_source)
    sync.atomic_write_json(run_dir/'validated_plan.json',plan)
    if not live:return {'dry_run':True,'n_evaluated':len(plan['effective']),'n_to_write':len(plan['to_write'])}
    # Freeze full absolute plan before first channel request. Not a pending order.
    tx['events'][did]={'status':'prepared','event':event,'trigger':'manual_review','artifact':artifact,'plan':plan,'to_write':plan['to_write'],'write_ok_keys':[],'created_at':sync.now_sh()}
    tx['active']=did
    sync.atomic_write_json(txpath,tx)
    prior=tx['events'][did]
   if not live:raise RuntimeError('prepared transaction requires explicit live recovery')
   evrec=tx['events'][did]

   # Adopt original API evidence into durable write_ok_keys. Never invent success.
   adopted=None
   audit_candidates=[]
   if adopt_write_audit_path:
    audit_candidates.append((Path(adopt_write_audit_path), False, not adopt_require_complete))
   existing_audit=run_dir/'write_api_results.json'
   if evrec.get('write_ok_keys'):
    pass
   elif existing_audit.is_file() and not adopt_write_audit_path:
    # Prepared retry after crash: formally adopt the same-run incremental audit if it validates.
    audit_candidates.append((existing_audit, True, True))
   for path, auto, allow_partial in audit_candidates:
    adopted=_adopt_from_path(
     path,
     plan,
     required_sha256=require_audit_sha256 if not auto else None,
     allow_partial=allow_partial,
     allow_reused=False,
    )
    adopted['auto']=auto
    evrec['write_ok_keys']=list(adopted['ok_keys'])
    evrec['write_evidence']=[{k:adopted[k] for k in ('path','sha256','adopted_at','n_ok','n_expected','complete','auto','missing_ok_keys')}]
    evrec['status']='prepared'
    tx['active']=did
    sync.atomic_write_json(txpath,tx)

   skip=set(evrec.get('write_ok_keys') or [])
   # API 200 can still leave later date ranges unapplied. Re-POST those
   # listings at the same frozen absolute P; do not invent a new decision.
   failed_tails=set()
   for cell in evrec.get('verify_written_failures') or []:
    for ch in cell.get('channels') or []:
     if not ch.get('ok') and ch.get('channel_type') and ch.get('listing_tail'):
      failed_tails.add((ch['channel_type'], str(ch['listing_tail'])))
   if failed_tails:
    skip={k for k in skip if not any(k.startswith(ch+':') and k.endswith(tail) for ch,tail in failed_tails)}
   # User-authorized merchant-backend confirm: do not re-POST excluded 超团
   # or EBooking-confirmed listings even if Hostex written-cell readback failed.
   if merchant_backend_confirm:
    hold_tails=confirm_listing_tails(merchant_backend_confirm)
    orig=set(evrec.get('write_ok_keys') or [])
    skip |= {k for k in orig if any(k.startswith(ch+':') and k.endswith(tail) for ch,tail in hold_tails)}
   written_cells, hold_cells = split_written_and_hold(plan)

   if written_cells:
    # Never overwrite original API audit; recovery posts (if any) go to a new file.
    origin_audit=run_dir/'write_api_results.json'
    if origin_audit.is_file():
     audit_path=run_dir/f"write_api_results_recovery_{int(time.time())}.json"
    else:
     audit_path=origin_audit
    exclude_listing_keys=set()
    if merchant_backend_confirm:
      for r in merchant_backend_confirm.get('exclude_hostex_listings') or []:
        lid=str(r.get('listing_id') or '')
        if lid:
          exclude_listing_keys.add(f"{(r.get('channel_type') or 'meituan_hotel')}:{lid}")
    wr=execute_writes(written_cells, live=True, transport=transport, audit_path=audit_path, skip_ok_keys=skip or None, exclude_listing_keys=exclude_listing_keys or None)
   else:
    wr={'live':True,'posted':False,'n_requests':0,'n_ok':0,'n_fail':0,'results':[],'ok_keys':[]}

   # Persist accepted keys immediately so a later crash/verify gap cannot re-POST them.
   merged_keys=list(dict.fromkeys(list(skip)+list(wr.get('ok_keys') or [])))
   evrec['write_ok_keys']=merged_keys
   evrec['last_write']={
    'at':sync.now_sh(),
    'n_requests':wr.get('n_requests'),
    'n_ok':wr.get('n_ok'),
    'n_fail':wr.get('n_fail'),
    'n_reused':sum(1 for x in (wr.get('results') or []) if x.get('reused')),
   }
   evrec['status']='prepared'
   tx['active']=did
   sync.atomic_write_json(txpath,tx)
   wr_out={
    **{k:wr[k] for k in wr if k!='results'},
    'ok_keys':wr.get('ok_keys') or [],
    'durable_write_ok_keys':merged_keys,
    'n_requests':wr.get('n_requests'),
    'results':wr.get('results') or [],
   }
   wr_path=run_dir/'write_result.json'
   if wr_path.is_file():
    wr_path=run_dir/f"write_result_recovery_{int(time.time())}.json"
   sync.atomic_write_json(wr_path, wr_out)

   posted_this_run=int(wr.get('n_requests') or 0)>0
   if wr.get('n_fail'):
    raise RuntimeError('partial price failure; frozen transaction left active for exact retry')

   post=fetch_quotes(plan['scope']['start_date'],plan['scope']['end_date'],transport=transport, allow_missing_listing_ids=[r.get('listing_id') for r in (merchant_backend_confirm or {}).get('exclude_hostex_listings') or [] if r.get('listing_id')])
   written_checks=verify(written_cells, post) if written_cells else []
   hold_checks=verify(hold_cells, post) if hold_cells else []
   merchant_applied=None
   ledger_written_checks=written_checks
   if merchant_backend_confirm:
    merchant_applied=apply_merchant_backend_confirm(written_checks, merchant_backend_confirm)
    written_checks=merchant_applied['close_checks']
    ledger_written_checks=merchant_applied['ledger_cells']
    # 超团 must not be included in hold verification either (same authorized exclusions).
    if hold_checks:
     hold_applied=apply_merchant_backend_confirm(hold_checks, merchant_backend_confirm)
     hold_checks=hold_applied['close_checks']
     merchant_applied=dict(merchant_applied)
     merchant_applied['excluded_notes']=list(merchant_applied.get('excluded_notes') or [])+list(hold_applied.get('excluded_notes') or [])
    evrec['merchant_backend_confirm']={
     'authorization_source':merchant_backend_confirm.get('authorization_source'),
     'authorization_sources':merchant_backend_confirm.get('authorization_sources'),
     'close_instruction':merchant_backend_confirm.get('close_instruction'),
     'n_excluded':len(merchant_applied.get('excluded_notes') or []),
     'n_hangpai_diffs':len(merchant_applied.get('hangpai_diffs') or []),
    }
    sync.atomic_write_json(txpath,tx)
   classified=classify_verify(written_checks, hold_checks)
   classified_ledger=classify_verify(ledger_written_checks, hold_checks)
   checks=written_checks+hold_checks
   sync.atomic_write_json(run_dir/'postcheck_quotes_private.json',{'pulled_at':sync.now_sh(),'quotes':post})
   sync.atomic_write_json(run_dir/'verify_all_cells.json',{
    'pulled_at':sync.now_sh(),
    'written_checks':written_checks,
    'hold_checks':hold_checks,
    'classification':{k:classified[k] for k in classified if k not in ('written_failures','hold_anomalies','verified_cells')},
    'grid_all_ok':classified['grid_all_ok'],
    'checks':checks,
   })

   if not classified['written_ok']:
    evrec['last_error']='written_cell_readback_failed'
    evrec['verify_written_failures']=classified['written_failures']
    sync.atomic_write_json(txpath,tx)
    raise RuntimeError('written-cell readback verification failed; frozen transaction left active for exact retry; no ledger apply')

   hold_anomaly_rows=[]
   if classified['hold_anomalies']:
    hold_anomaly_rows=anomaly_records(did, classified['hold_anomalies'], kind='hold_cell_readback_drift')
    append_readback_anomalies(STATE/'readback_anomalies.json', hold_anomaly_rows, decision_id=did)
    evrec['hold_anomalies']=hold_anomaly_rows
    sync.atomic_write_json(txpath,tx)

   if merchant_applied and merchant_applied.get('hangpai_diffs'):
    hangpai_rows=anomaly_records(did, merchant_applied['hangpai_diffs'], kind='merchant_backend_confirmed_hangpai_differs_from_plan')
    for row, cell in zip(hangpai_rows, merchant_applied['hangpai_diffs']):
     row['note']='user-confirmed EBooking hangpai differs from frozen plan P; not ledgered at plan P; close authorized'
     row['P_confirmed']=next((ch.get('merchant_backend_hangpai') for ch in (cell.get('channels') or []) if ch.get('merchant_backend_hangpai') is not None), None)
    append_readback_anomalies(STATE/'readback_anomalies.json', hangpai_rows, decision_id=did)
    evrec['merchant_hangpai_diffs']=hangpai_rows
    sync.atomic_write_json(txpath,tx)
    sync.atomic_write_json(run_dir/'merchant_backend_confirm_applied.json',{
     'at':sync.now_sh(),
     'authorization_source':merchant_backend_confirm.get('authorization_source'),
     'excluded_notes':merchant_applied.get('excluded_notes') or [],
     'hangpai_diffs':merchant_applied.get('hangpai_diffs') or [],
     'n_ledger_written':len(merchant_applied.get('ledger_cells') or []),
    })
   ledger_cells=cells_for_ledger(plan, classified_ledger)
   ledger=StrategyLedger(STATE/'strategy_ledger_v1.json').load()
   already=bool(ledger_cells) and all(
    (ledger.get(c['stay_date'],c['room_type']) or {}).get('decision_id')==did
    and (ledger.get(c['stay_date'],c['room_type']) or {}).get('P_strategy')==c['P_proposed']
    for c in ledger_cells
   )
   if ledger_cells and not already:
    for c in ledger_cells:
     k=key(c)
     if not ledger.get(c['stay_date'],c['room_type']):
      b=plan['bases'][k];ledger.data['cells'][k]={'stay_date':c['stay_date'],'room_type':c['room_type'],'P_strategy':b['P_live_observed'],'P_monthly_or_temp_base':b['P_base_llm'],'source':'current_month_LLM_base_from_official_live_and_history','base_provenance':b}
    ledger.apply_decision(cells=ledger_cells,decision_id=did,reason='manual_review_current_month_LLM_live_verified',dry_run=False)
   if weidian_publish_enabled():
    try:
     publish_weidian_final_from_ledger(STATE/'strategy_ledger_v1.json',trigger=f'manual_review:{did}',date_lo='2026-11-20',date_hi='2026-12-31')
    except Exception:
     pass
   # apply_decision intentionally constructs fresh entries. Restore attributed
   # base provenance before receipt, also on recovery after a ledger-save crash.
   base_metadata_changed=False
   for k,b in plan['bases'].items():
    if k not in {key(c) for c in ledger_cells}:
     continue
    if ledger.data['cells'][k].get('base_provenance')!=b:
     ledger.data['cells'][k]['base_provenance']=b;base_metadata_changed=True
   if base_metadata_changed:ledger.save()

   prior_ok=len(merged_keys)
   summary={
    'decision_id':did,
    'trigger':'manual_review',
    'scope':plan['scope'],
    'at':sync.now_sh(),
    'n_evaluated':len(plan['effective']),
    'n_written_cells':len(written_cells),
    'n_hold_cells':len(hold_cells),
    'n_ledger_applied':len(ledger_cells),
    'n_verify_ok':sum(1 for c in checks if c.get('ok')),
    'n_hold_anomalies':classified['n_hold_anomalies'],
    'n_merchant_hangpai_diffs':len((merchant_applied or {}).get('hangpai_diffs') or []),
    'merchant_backend_confirm':bool(merchant_backend_confirm),
    'grid_all_ok':classified['grid_all_ok'] and not ((merchant_applied or {}).get('hangpai_diffs')),
    'written_verify_ok':classified['written_ok'],
    'posted_this_run':posted_this_run,
    'new_posts':int(wr.get('n_requests') or 0),
    'posted':posted_this_run,
    'prior_write_ok_count':prior_ok,
    'write_committed':bool(written_cells) and prior_ok>0 and classified['written_ok'],
    'write':{k:wr[k] for k in ['n_requests','n_ok','n_fail'] if k in wr},
    'write_ok_keys_count':prior_ok,
    'adopted_write_evidence':bool(adopted),
    'base_initialized':len(plan['bases']),
    'decisions':plan['decisions'],
    'network_exactly_once':False,
    'ctrip_caliber':'sell P sent; exact P or existing 0.88P net-band readback compatibility, not OTA frontend',
    'hold_anomalies':[
     {'stay_date':r['stay_date'],'room_type':r['room_type'],'P_effective':r['P_effective'],
      'channels':r['channels']}
     for r in hold_anomaly_rows
    ],
   }
   if not written_cells:
    summary['write_committed']=False
    summary['posted']=False
    summary['posted_this_run']=False
   ov=plan.get('user_authorized_protection_override')
   if ov:
    written=[{'stay_date':d['stay_date'],'room_type':d['room_type'],'P_before':d['P_before'],'P_after':d['P_effective'],'action':d['action'],'reason':d['reason'],'readback_ok':next((c['ok'] for c in checks if c['stay_date']==d['stay_date'] and c['room_type']==d['room_type']),None)} for d in plan['decisions'] if d['action']=='write']
    audit={'at':summary['at'],'authorization_source':ov['authorization_source'],'decision_id':did,'cells':written}
    summary['user_authorized_protection_override']=audit
    append_override_audit(audit)
   sov=plan.get('user_authorized_sold_out_price_update')
   if sov:
    saudit={'at':summary['at'],'authorization_source':sov['authorization_source'],'decision_id':did,'cells':sov.get('cells') or []}
    summary['user_authorized_sold_out_price_update']=saudit
    append_sold_out_audit(saudit)
   evrec['status']='done'
   evrec['summary']=summary
   tx['active']=None
   sync.atomic_write_json(txpath,tx)
   sync.atomic_write_json(run_dir/'success_receipt.json',summary)
   _wechat_notify_safe(summary=summary, live=True)
   return summary

def main(argv=None):
 ap=argparse.ArgumentParser()
 ap.add_argument('--artifact-json',required=True)
 ap.add_argument('--run-dir',required=True)
 ap.add_argument('--owner-file',required=True)
 ap.add_argument('--live',action='store_true')
 ap.add_argument('--allow-user-authorized-protection-override',action='store_true')
 ap.add_argument('--allow-sold-out-price-update',action='store_true',help='explicit user authorization required; default still refuses sold-out cell price changes')
 ap.add_argument('--authorization-source')
 ap.add_argument('--mock-transport',action='store_true',help='tests only: no network')
 ap.add_argument('--mock-calendar-json',help='tests only: seed MockTransport calendar')
 ap.add_argument('--adopt-write-audit',help='formal path to original write_api_results/write_result evidence')
 ap.add_argument('--require-audit-sha256',help='refuse adoption unless evidence file hash matches')
 ap.add_argument('--adopt-require-complete',action='store_true',help='refuse unless audit covers every to_write listing')
 ap.add_argument('--allow-merchant-backend-confirm',action='store_true',help='explicit user authorization to close using merchant EBooking hangpai confirmation')
 ap.add_argument('--merchant-backend-confirm-json',help='JSON file with authorized 超团 exclusions and confirmed hangpai')
 a=ap.parse_args(argv)
 needs_auth=bool(a.allow_user_authorized_protection_override or a.allow_sold_out_price_update or a.allow_merchant_backend_confirm)
 if needs_auth!=bool(a.authorization_source):ap.error('authorization source must be supplied together with --allow-user-authorized-protection-override, --allow-sold-out-price-update, and/or --allow-merchant-backend-confirm')
 if bool(a.allow_merchant_backend_confirm)!=bool(a.merchant_backend_confirm_json):ap.error('--allow-merchant-backend-confirm and --merchant-backend-confirm-json must be used together')
 confirm=None
 if a.allow_merchant_backend_confirm:
  raw=json.loads(Path(a.merchant_backend_confirm_json).read_text(encoding='utf-8'))
  confirm=load_merchant_backend_confirm(raw, required_authorization_source=a.authorization_source)
 transport=None
 if a.mock_transport:
  transport=MockTransport()
  if a.mock_calendar_json:
   cal=json.loads(Path(a.mock_calendar_json).read_text(encoding='utf-8'))
   # list of {channel_type,stay_date,listing_id,price}
   _seed_calendar_from_quotes(transport, cal if isinstance(cal,list) else cal.get('quotes') or [])
 try:
  result=run(
   read(a.artifact_json),
   Path(a.run_dir),
   read(a.owner_file)['owner_token'],
   a.live,
   authorization_source=a.authorization_source if a.allow_user_authorized_protection_override else None,
   allow_sold_out_price_update=bool(a.allow_sold_out_price_update),
   sold_out_authorization_source=a.authorization_source if a.allow_sold_out_price_update else None,
   transport=transport,
   adopt_write_audit_path=a.adopt_write_audit,
   require_audit_sha256=a.require_audit_sha256,
   adopt_require_complete=a.adopt_require_complete,
   merchant_backend_confirm=confirm,
  )
  print(json.dumps({k:v for k,v in result.items() if k!='decisions'},ensure_ascii=False));return 0
 except Exception as e:
  sync.atomic_write_json(Path(a.run_dir)/'last_error.json',{'at':sync.now_sh(),'error':str(e),'note':'No new price decision during recovery. Inspect frozen active journal before any retry.'});print(json.dumps({'error':str(e)},ensure_ascii=False),file=sys.stderr);return 5
if __name__=='__main__':raise SystemExit(main())
