"""Opt-in bounded A/B integration acceptance: acquire one additional workbench.

This is a test driver, not a replacement for C's production Runner/Executor.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from copy import deepcopy
from pathlib import Path

from .api import MinecraftClient, MinecraftError, TransportError, _redact, validate_action
from .config import load_env_file
from .exploration import rank_targets
from .perception import observe_world, utc_now
from .planner import OpenAIPlanner, decode_decision

LOG_TYPES = ['oak_log', 'birch_log', 'spruce_log', 'cherry_log']
OUTPUT = Path(__file__).resolve().parents[2] / 'test' / 'cache' / 'member-a-task.json'


def _counts(world):
    return deepcopy(world['inventory']['counts'])


def _validate_task_decision(world, decision):
    """Restrict the test to observed wood, movement, planks and a workbench."""
    action, args = decision['action'], decision['args']
    validate_action(action, args)
    if action not in {'dig','craft','move_to','find_blocks','get_block','get_entities','inventory','status','wait'}:
        raise ValueError('action_outside_test_task')
    if action == 'craft':
        item = args.get('item', '')
        if item != 'crafting_table' and item not in {name.replace('_log','_planks') for name in LOG_TYPES}:
            raise ValueError('craft_outside_test_task')
        if args.get('count',1) > (1 if item=='crafting_table' else 4):
            raise ValueError('craft_count_outside_test_task')
    if action not in {'dig','get_block','move_to'}:
        return
    targets = rank_targets(world,limit=max(1,len(world.get('blocks',[]))+len(world.get('entities',[]))))
    if action in {'dig','get_block'}:
        pos = args.get('pos', [args.get(k) for k in ('x','y','z')])
        if not any(t['kind']=='block' and t['pos']==pos and
                   (action!='dig' or t['name'] in LOG_TYPES) for t in targets):
            raise ValueError('target_not_fresh_or_grounded')
    elif 'entity_id' in args:
        if not any(t['kind']=='entity' and t['id']==args['entity_id'] for t in targets):
            raise ValueError('entity_not_fresh_or_grounded')
    else:
        pos = args.get('pos')
        x, z = (pos[0],pos[2]) if pos is not None else (args.get('x'),args.get('z'))
        if not any(t['pos'][0]==x and t['pos'][2]==z for t in targets):
            raise ValueError('move_not_grounded')


def evaluate_task(client, planner, *, max_steps=12, max_seconds=180, progress=False):
    start = time.perf_counter()
    report = {'at':utc_now(), 'outcome':'incomplete', 'model_calls':0,
              'steps':[], 'max_steps':max_steps, 'max_seconds':max_seconds}
    since, recent, goal_count, consecutive_errors = 0, [], None, 0
    for step in range(1,max_steps+1):
        if time.perf_counter()-start >= max_seconds:
            report['outcome']='time_budget'
            break
        row={'step':step,'timings_ms':{}}
        report['steps'].append(row)
        try:
            t=time.perf_counter()
            world=observe_world(client,since=since,block_types=LOG_TYPES,radius=24,limit=10,
                                include_advancements=False)
            since=world['events']['last_seq']
            row['timings_ms']['observe']=(time.perf_counter()-t)*1000
            row['inventory_before']=_counts(world)
            report['final_inventory']=_counts(world)
            if goal_count is None:
                report['initial_inventory']=_counts(world)
                goal_count=world['inventory']['counts'].get('crafting_table',0)+1
                report['goal_count']=goal_count
            if world['status'].get('ready') is not True or world['status'].get('alive') is not True:
                row['error_code']='not_ready_or_alive'
                time.sleep(1)
                continue
            if world['status'].get('busy'):
                row['error_code']='busy'
                time.sleep(1)
                continue
            candidates=rank_targets(world,LOG_TYPES,limit=10)
            row['candidates']=[{'name':c['name'],'pos':c['pos'],'source':c['source']} for c in candidates]
            view={k:deepcopy(world[k]) for k in ('status','inventory','blocks','entities','events','advancements','errors')}
            # Never send raw chat, usernames or the full evidence ledger to the model.
            view['status'].pop('username',None)
            view['events']['events']=[{k:e[k] for k in ('seq','type','item','count') if k in e}
                                     for e in world['events']['events']]
            view['candidates']=[{k:c[k] for k in ('name','pos','distance','risk','move_to','dig') if k in c}
                                for c in candidates]
            goal=(f'本次测试只需让背包 crafting_table 数量达到 {goal_count}。'
                  '按原木→对应木板→工作台完成，使用背包已有材料。'
                  '不做工具、不放工作台、不战斗。候选是实际观察，dig 会自动走到可挖距离。'
                  '移动不必指定树顶高度；缺少材料先补齐。每轮会重新查询库存。')
            observation={'goal':goal,'step':step,'world':view,'recent':recent[-4:],
                         'known_positions':[c['pos'] for c in candidates],
                         'time_budget':{'remaining_seconds':max_seconds-(time.perf_counter()-start)}}
            t=time.perf_counter()
            report['model_calls']+=1
            try:
                decision=decode_decision(json.dumps(planner.decide(observation),ensure_ascii=False))
            finally:
                row['timings_ms']['planner']=(time.perf_counter()-t)*1000
            row['decision']=decision
            _validate_task_decision(world,decision)
            if progress:
                print(json.dumps({'step':step,'action':decision['action'],'args':decision['args'],
                                  'planner_ms':round(row['timings_ms']['planner'],1)},ensure_ascii=False),flush=True)
            if time.perf_counter()-start >= max_seconds:
                report['outcome']='time_budget'
                break
            t=time.perf_counter()
            action,args=decision['action'],decision['args']
            try:
                if action=='wait':
                    time.sleep(min(args.get('seconds',1),2))
                    result={'waited':min(args.get('seconds',1),2)}
                elif action in {'find_blocks','get_block','get_entities','inventory','status'}:
                    result=client.observe(action,args)
                else:
                    result=client.act(action,args)
            finally:
                row['timings_ms']['execute']=(time.perf_counter()-t)*1000
            row['result']={k:deepcopy(result[k]) for k in
                           ('pos','dug','dig_ms','gained','crafted','used_table','interrupted_by') if k in result}
            t=time.perf_counter()
            from .perception import normalize_inventory
            after=normalize_inventory(client.observe('inventory'))['counts']
            row['timings_ms']['verify']=(time.perf_counter()-t)*1000
            row['inventory_after']=after
            report['final_inventory']=after
            consecutive_errors=0
            recent.append({'action':action,'args':args,'result':row['result'],'inventory':after})
            if after.get('crafting_table',0)>=goal_count:
                report['outcome']='complete'
                break
        except (MinecraftError,TransportError,RuntimeError,ValueError) as exc:
            row['error_code']=getattr(exc,'code',type(exc).__name__)
            row['error_message']=_redact(str(exc), (getattr(planner,'api_key',None),
                                                   getattr(client,'token',None),
                                                   os.environ.get('MC_AGENT_PASSWORD')))
            if isinstance(exc,ValueError): row['validation_error']=str(exc)
            if isinstance(exc,TransportError) and row.get('decision',{}).get('action') in {'dig','craft','move_to'}:
                row['action_outcome_unknown']=True
            recent.append({'error':{'code':row['error_code'],
                                    'message':row['error_message']}})
            consecutive_errors+=1
            if progress: print(json.dumps({'step':step,'error_code':row['error_code']},ensure_ascii=False),flush=True)
            if consecutive_errors >= 3:
                report['outcome']='repeated_error'
                break
    if goal_count is not None and report['outcome']!='complete':
        # A lost action response is not a failed action. Resynchronize once,
        # especially if the last craft timed out after the server applied it.
        from .perception import normalize_inventory
        try:
            report['final_inventory']=normalize_inventory(client.observe('inventory'))['counts']
            if report['final_inventory'].get('crafting_table',0)>=goal_count:
                report['outcome']='complete'
                report['resolved_by_final_inventory']=True
        except (MinecraftError,TransportError) as exc:
            report['final_verification_error']=getattr(exc,'code',type(exc).__name__)
    report['elapsed_seconds']=round(time.perf_counter()-start,3)
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',help='Allow real model calls and wood/workbench game actions')
    parser.add_argument('--max-steps',type=int,default=12)
    parser.add_argument('--max-seconds',type=int,default=180)
    parser.add_argument('--output',type=Path,default=OUTPUT)
    opts=parser.parse_args(argv)
    if not opts.live: parser.error('Real task execution requires --live')
    if not 1<=opts.max_steps<=20 or not 1<=opts.max_seconds<=600: parser.error('Invalid test budget')
    load_env_file()
    base=os.environ.get('MC_AGENT_API_URL','https://apiin.nmo.net.cn/api/v1')
    if not base.startswith('https://'): parser.error('Live credentials require HTTPS')
    # dig includes automatic pathfinding: the earlier 12s probe timeout was
    # shorter than valid game actions. Keep the production Client's 40s budget.
    client=MinecraftClient(base,timeout=40)
    report=None
    try:
        client.login(os.environ['MC_AGENT_USERNAME'],os.environ['MC_AGENT_PASSWORD'])
        client.ready(timeout_seconds=60)
        planner=OpenAIPlanner.from_env()
        planner.timeout=min(30,opts.max_seconds)
        report=evaluate_task(client,planner,max_steps=opts.max_steps,max_seconds=opts.max_seconds,progress=True)
        report['model']=planner.model
    except Exception as exc:
        report={'at':utc_now(),'outcome':'failed','error_type':type(exc).__name__,
                'error_code':getattr(exc,'code',None)}
    finally:
        try:
            client.close()
            if report is not None: report['cleanup']='closed'
        except (MinecraftError,TransportError):
            if report is not None: report['cleanup']='unconfirmed'
    opts.output.parent.mkdir(parents=True,exist_ok=True)
    opts.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k!='steps'},ensure_ascii=False))
    print(json.dumps({'report':str(opts.output)},ensure_ascii=False))
    return 0 if report['outcome']=='complete' else 2


if __name__=='__main__':
    raise SystemExit(main())
