"""Launch a selected native framework on the customer's GPU machine."""
from copy import deepcopy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4
from urllib.parse import quote
from . import training_jobs as jobs
from .training_configuration import launch_request
from .integrations import get_framework
from .client_settings import default_config_path


def prepare(manager, identifier, run, trainer, *, mode, name, directory, config, recovery=None, framework="verl"):
    body = launch_request(run,trainer,mode=mode,validation_run=recovery["configuration"].get("validation_run") if recovery else None)
    body["framework"] = framework
    adapter = get_framework(framework)
    cfg = jobs.validate_config({},body)
    root = Path(directory).expanduser().absolute()
    # An existing directory may contain an uncertain launch or old weights.
    root.mkdir(mode=0o700,parents=True,exist_ok=False)
    if root.resolve()!=root or root.stat().st_mode & 0o077:
        raise ValueError('TRAINING_DIRECTORY_MUST_BE_PRIVATE')
    # A new process launch cannot adopt an earlier registration after losing its
    # acknowledgement, even when the caller chooses a different output directory.
    request = {**body,'name':name,'launch_id':uuid4().hex}
    jobs._write(root/'registration-intent.json',{'idempotency_key':identifier,'request':request})
    if recovery is None:
        registered = manager.request('/local-trainings',request,identifier=identifier)
    else:
        request = {**recovery['configuration'],'launch_id':request['launch_id']}
        jobs._write(root/'registration-intent.json',{'idempotency_key':identifier,'request':request,'recovery':recovery})
        registered = manager.request('/local-trainings/'+quote(identifier,safe='')+'/resume',{k:v for k,v in recovery.items() if k!='mode'} | {'attempt_id':request['launch_id']})
    training_id = registered['training_id']
    jobs._write(root/'registration.json',registered)
    print(json.dumps({'training_id':training_id,'directory':str(root)},ensure_ascii=False),flush=True)
    try:
        for partition in ('train','validation'):
            target = root/partition; target.mkdir(mode=0o700)
            fd = os.open(target/'samples.jsonl',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w',encoding='utf-8') as stream:
                offset, resolved, seen = 0, None, set()
                while True:
                    projection = manager.request('/local-trainings/'+quote(training_id,safe='')+
                        '/inputs/'+partition+'?offset='+str(offset)+'&limit=128')
                    if projection.get('offset') != offset or 'next_offset' not in projection:
                        raise ValueError('LOCAL_TRAINING_PAGINATION_REQUIRED')
                    if resolved is None:
                        resolved = projection['run']
                        jobs._write(target/'train.yaml',resolved,as_yaml=True)
                    elif projection['run'] != resolved:
                        raise ValueError('TRAINING_INPUT_CONFIG_CHANGED')
                    samples = projection['samples']
                    if not isinstance(samples,list) or len(samples)>128:
                        raise ValueError('INVALID_TRAINING_INPUT_PAGE')
                    for sample in samples:
                        if set(sample)!= {'task'}: raise ValueError('PUBLIC_TRAINING_PROJECTION_REQUIRED')
                        identity = json.dumps([sample['task']['dataset'],sample['task']['sample_id']],sort_keys=True)
                        if identity in seen: raise ValueError('DUPLICATE_TRAINING_SAMPLE')
                        seen.add(identity)
                        stream.write(json.dumps(sample,ensure_ascii=False)+'\n')
                    cursor = projection['next_offset']
                    if cursor is None: break
                    if type(cursor) is not int or not samples or cursor != offset+len(samples):
                        raise ValueError('INVALID_TRAINING_INPUT_CURSOR')
                    offset = cursor
        if jobs._sample_identities(root/'train/samples.jsonl') & jobs._sample_identities(root/'validation/samples.jsonl'):
            raise ValueError('TRAIN_VALIDATION_OVERLAP')
        cfg['uenv']['training_attempt_id'] = registered['training_attempt_id']
        if recovery:
            adapter.resume_config(cfg,recovery['checkpoint_path'])
        cfg['uenv'].update(listen_host='127.0.0.1',advertise_host='127.0.0.1',tls=None)
        adapter.configure_recipe(cfg,root,root/'train',root/'validation',
            Path(config or default_config_path()).expanduser().absolute(),training_id)
    except BaseException:
        outcome = {'state':'failed','stage':'preparation','reporting_confirmed':False}
        jobs._write(root/'local-outcome.json',outcome)
        try:
            manager.request('/local-trainings/'+quote(training_id,safe='')+'/stop',{'training_attempt_id':registered['training_attempt_id']})
            manager.request('/local-trainings/'+quote(training_id,safe='')+'/observe',{'state':'failed','training_attempt_id':registered['training_attempt_id']})
            outcome['reporting_confirmed'] = True
            jobs._write(root/'local-outcome.json',outcome)
        except Exception:
            pass  # Preserve the original failure and the unconfirmed local record.
        raise
    return root,training_id


def start(manager, identifier, run, trainer, *, mode='sync',name='',directory=None,config=None,recovery=None,reconnect_timeout=120,framework="verl"):
    if not 1 <= reconnect_timeout <= 900: raise ValueError('INVALID_RECONNECT_TIMEOUT')
    # Quota preflight happens before loading the model and is not a reservation.
    quota=manager.request('/quota')
    if quota['pending_runs']>=quota['policy']['max_pending_runs'] or quota['queued_episodes']>=quota['policy']['max_queued_episodes']:
        raise ValueError('WORKSPACE_QUOTA_EXCEEDED')
    # Check the same installed interpreter before registering GPU work. No remote
    # installer, ssh or process manager is involved on the customer's machine.
    adapter = get_framework(framework)
    adapter.preflight()
    directory = directory or Path('results')/identifier
    root,training_id = prepare(manager,identifier,run,trainer,mode=mode,name=name,directory=directory,config=config,recovery=recovery,framework=framework)
    attempt=json.loads((root/'registration.json').read_text())['training_attempt_id']
    prefix = '/local-trainings/'+quote(training_id,safe='')
    jobs._write(root/'launch-intent.json',{'training_id':training_id})
    lease=(root/'process.lock').open('a')
    import fcntl
    fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
    process = None
    state = 'failed'
    cursor = 0
    latest_metrics = None
    runtime = ExitStack()
    try:
        environment = None
        if hasattr(adapter, 'local_runtime'):
            environment = dict(os.environ, **runtime.enter_context(adapter.local_runtime(root)))
        # The shared driver starts the selected framework's native entrypoint.
        process = subprocess.Popen([sys.executable,'-m','uenv.bridge.training_jobs',
                                    'driver','--directory',str(root),'--mode',mode,'--framework',framework],
                                   start_new_session=True,env=environment)
        jobs._write(root/'process.json',{'pid':process.pid})
        while process.poll() is None:
            observation = {'state':'running'}
            page = read_metrics(root,adapter,cursor)
            if page['records']:
                from .training_management import metric_summary
                latest_metrics = metric_summary(max(page['records'],key=lambda r:r['step']),framework)
            if latest_metrics is not None:
                observation['metrics'] = latest_metrics
            response = report(manager,prefix,observation,attempt,reconnect_timeout,process)
            cursor = page['next_offset']
            if response['stop_requested']:
                state = 'cancelled'
                break
            time.sleep(2)
        else:
            state = 'completed' if process.returncode==0 else 'failed'
    except KeyboardInterrupt:
        state = 'cancelled'
        raise
    finally:
        if process is not None and process.poll() is None:
            import signal
            os.killpg(process.pid,signal.SIGTERM)
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL); process.wait()
        jobs._write(root/'local-outcome.json',{'state':state})
        if state != 'completed':
            try: manager.request(prefix+'/stop',{'training_attempt_id':attempt})
            except Exception: pass  # Final observation records failure; original error wins.
        cleanup_error = None
        if hasattr(adapter,'cleanup_local'):
            try:
                adapter.cleanup_local(root)
            except Exception as error:
                cleanup_error = error
                state = 'failed'
        try:
            runtime.close()
        except Exception as error:
            cleanup_error = error
            state = 'failed'
        observation = {'state':state}
        if hasattr(adapter,'cleanup_local'):
            observation['resources_released'] = cleanup_error is None
        if cleanup_error is not None:
            observation['error'] = 'TRAINING_RESOURCE_CLEANUP_FAILED'
        while True:
            page = read_metrics(root,adapter,cursor)
            if page['records']:
                from .training_management import metric_summary
                latest_metrics = metric_summary(max(page['records'],key=lambda r:r['step']),framework)
            if page['next_offset']==cursor or not page['records']: break
            cursor = page['next_offset']
        if latest_metrics is not None:
            observation['metrics'] = latest_metrics
        try:
            report(manager,prefix,observation,attempt,reconnect_timeout,None)
            jobs._write(root/'local-outcome.json',{'state':state,'reporting_confirmed':True})
        finally:
            lease.close()
        if cleanup_error is not None:
            raise RuntimeError('TRAINING_RESOURCE_CLEANUP_FAILED') from cleanup_error
    if state=='failed': raise RuntimeError('LOCAL_TRAINING_FAILED')
    return {'training_id':training_id,'state':state,'directory':str(root)}


def report(manager,prefix,observation,attempt,timeout,process):
    import urllib.error
    from .management_gateway import GatewayError
    deadline=time.monotonic()+timeout
    while True:
        try:
            # A lost response must not consume the whole reconnect budget.
            # Retry the same observation on a fresh connection while time remains.
            request_timeout = min(10, max(.1, deadline-time.monotonic()))
            return manager.request(prefix+'/observe',{**observation,'training_attempt_id':attempt},timeout=request_timeout)
        except (urllib.error.URLError,ConnectionError,TimeoutError,GatewayError) as error:
            # Authorization/config errors are terminal; only transport/overload is retried.
            if isinstance(error,GatewayError) and error.status not in {429,502,503,504}: raise
            if isinstance(error,urllib.error.HTTPError) and error.code not in {429,502,503,504}: raise
            if time.monotonic()>=deadline: raise RuntimeError('TRAINING_RECONNECT_TIMEOUT') from error
            if process is not None and process.poll() is not None: raise
            time.sleep(min(2,max(0,deadline-time.monotonic())))


def resume(manager,previous,checkpoint,*,directory,config=None,reconnect_timeout=120):
    previous=Path(previous).expanduser().resolve(strict=True)
    checkpoint=Path(checkpoint).expanduser().resolve(strict=True)
    if not checkpoint.is_relative_to(previous/'checkpoints'): raise ValueError('CHECKPOINT_OUTSIDE_TRAINING_DIRECTORY')
    request=json.loads((previous/'registration-intent.json').read_text())['request']
    framework=request.get('framework','verl')
    adapter=get_framework(framework)
    if not hasattr(adapter,'resume_config'): raise ValueError('TRAINING_RECOVERY_NOT_SUPPORTED')
    candidates=adapter.checkpoints(previous)['checkpoints']
    selected=next((item for item in candidates if Path(item['path'])==checkpoint),None)
    if selected is None: raise ValueError('CHECKPOINT_NOT_COMMITTED')
    import fcntl
    with (previous/'process.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        registered=json.loads((previous/'registration.json').read_text())
        process_record=previous/'process.json'
        if not process_record.is_file(): raise ValueError('PREVIOUS_PROCESS_IDENTITY_UNKNOWN')
        pid=json.loads(process_record.read_text())['pid']
        if type(pid) is not int or pid<=1: raise ValueError('INVALID_PREVIOUS_PROCESS_ID')
        try: os.killpg(pid,0)
        except ProcessLookupError: pass
        else: raise ValueError('PREVIOUS_TRAINING_PROCESS_STILL_PRESENT')
        prefix='/local-trainings/'+quote(registered['training_id'],safe='')
        record=manager.request(prefix)
        if record.get('current_attempt_id')!=registered['training_attempt_id']: raise ValueError('STALE_TRAINING_ATTEMPT')
        if record.get('observation',{}).get('state') not in {'completed','failed','cancelled'}:
            manager.request(prefix+'/stop',{'training_attempt_id':registered['training_attempt_id']})
            report(manager,prefix,{'state':'failed'},registered['training_attempt_id'],reconnect_timeout,None)
        request=json.loads((previous/'registration-intent.json').read_text())['request']
        configuration={k:v for k,v in request.items() if k!='launch_id'}
        recovery={'previous_attempt_id':registered['training_attempt_id'],'checkpoint_path':str(checkpoint),
                  'checkpoint_step':selected['step'],'configuration':configuration}
        return start(manager,registered['training_id'],request['run'],request['trainer'],mode=request['mode'],
            name=request.get('name',''),directory=directory,config=config,recovery=recovery,reconnect_timeout=reconnect_timeout,framework=framework)


def read_metrics(root, adapter, cursor):
    if hasattr(adapter, "refresh_metrics"):
        adapter.refresh_metrics(root)
    return jobs.read_output(root, "metrics.jsonl", offset=cursor, limit=100)
