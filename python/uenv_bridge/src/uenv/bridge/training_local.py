"""Launch the selected native training driver on the customer's GPU machine."""
from copy import deepcopy
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import stat
from uuid import uuid4
from urllib.parse import quote
from . import training_jobs as jobs
from .training_configuration import launch_request
from .integrations import get_framework
from .client_settings import default_config_path


class _TrainingCancelled(RuntimeError):
    pass


def _check_preparation_status(manager, training_id, attempt):
    record = manager.request('/local-trainings/'+quote(training_id,safe=''))
    if record.get('current_attempt_id') != attempt:
        raise ValueError('STALE_TRAINING_ATTEMPT')
    if type(record.get('stop_requested')) is not bool:
        raise ValueError('INVALID_TRAINING_STOP_STATUS')
    if record['stop_requested']:
        raise _TrainingCancelled('LOCAL_TRAINING_CANCELLED')
    if (record.get('observation') or {}).get('state') in {'completed','failed','cancelled'}:
        raise ValueError('TRAINING_ALREADY_TERMINAL')


_PREPARED_FILES = ('registration-intent.json','registration.json','train.yaml',
                   'train/train.yaml','train/samples.jsonl',
                   'validation/train.yaml','validation/samples.jsonl')


def _private_root(directory):
    root = Path(directory).expanduser().absolute()
    if root.resolve(strict=True)!=root or root.stat().st_mode & 0o077 or root.stat().st_uid!=os.getuid():
        raise ValueError('TRAINING_DIRECTORY_MUST_BE_PRIVATE')
    return root


def _prepared_hashes(root, framework="verl"):
    hashes = {}
    for name in _PREPARED_FILES + getattr(get_framework(framework), "prepared_files", ()):
        path = root/name
        if path.resolve(strict=True)!=path:
            raise ValueError('PREPARED_TRAINING_SYMLINK')
        fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid!=os.getuid():
                raise ValueError('PREPARED_TRAINING_FILE_MUST_BE_PRIVATE')
            digest = hashlib.sha256()
            for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
            hashes[name] = digest.hexdigest()
    return hashes


def _client_config(config):
    return str(Path(config or default_config_path()).expanduser().absolute())


def _load_prepared(manager,root,identifier,run,trainer,mode,name,config,framework):
    marker = root/'prepared.json'
    if marker.is_symlink() or marker.stat().st_mode & 0o077 or marker.stat().st_uid!=os.getuid():
        raise ValueError('PREPARED_TRAINING_FILE_MUST_BE_PRIVATE')
    receipt = json.loads(marker.read_text())
    if receipt.get('version')!=1 or receipt.get('directory')!=str(root) or receipt.get('client_config')!=_client_config(config):
        raise ValueError('PREPARED_TRAINING_CONTEXT_CHANGED')
    if receipt.get('sha256')!=_prepared_hashes(root, framework):
        raise ValueError('PREPARED_TRAINING_FILES_CHANGED')
    registered = json.loads((root/'registration.json').read_text())
    if receipt.get('registration')!=registered:
        raise ValueError('PREPARED_TRAINING_IDENTITY_CHANGED')
    intent = json.loads((root/'registration-intent.json').read_text())
    body = launch_request(run,trainer,mode=mode)
    body["framework"] = framework
    jobs.validate_config({},body)
    expected = {**body,'name':name,'launch_id':intent['request']['launch_id']}
    recorded = dict(intent['request'])
    recorded.setdefault('framework', 'verl')  # Version-1 VeRL receipts predate framework selection.
    if intent.get('idempotency_key')!=identifier or recorded!=expected or 'recovery' in intent:
        raise ValueError('PREPARED_TRAINING_CONFIGURATION_CHANGED')
    # The formal status endpoint checks the logged-in owner as well as the attempt.
    _check_preparation_status(manager,registered['training_id'],registered['training_attempt_id'])
    return registered['training_id']


@contextmanager
def _process_lease(root):
    import fcntl
    fd = os.open(root/'process.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'a') as lease:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if any(os.path.lexists(root/name) for name in ('launch-intent.json','process.json','local-outcome.json')):
            raise ValueError('LOCAL_TRAINING_ALREADY_LAUNCHED_OR_TERMINAL')
        yield


def prepare(manager, identifier, run, trainer, *, mode, name, directory, config, recovery=None, staged=False, framework="verl"):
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
                    _check_preparation_status(manager,training_id,registered['training_attempt_id'])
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
        if staged:
            _check_preparation_status(manager,training_id,registered['training_attempt_id'])
            jobs._write(root/'prepared.json',{'version':1,'directory':str(root),
                'client_config':_client_config(config),'registration':registered,
                'sha256':_prepared_hashes(root, framework)})
    except BaseException as error:
        state = 'cancelled' if isinstance(error,_TrainingCancelled) else 'failed'
        outcome = {'state':state,'stage':'preparation','reporting_confirmed':False}
        jobs._write(root/'local-outcome.json',outcome)
        try:
            manager.request('/local-trainings/'+quote(training_id,safe='')+'/stop',{'training_attempt_id':registered['training_attempt_id']})
            manager.request('/local-trainings/'+quote(training_id,safe='')+'/observe',{'state':state,'training_attempt_id':registered['training_attempt_id']})
            outcome['reporting_confirmed'] = True
            jobs._write(root/'local-outcome.json',outcome)
        except Exception:
            pass  # Preserve the original failure and the unconfirmed local record.
        raise
    return root,training_id


def start(manager, identifier, run, trainer, *, mode='sync',name='',directory=None,config=None,recovery=None,reconnect_timeout=120,prepare_only=False,prepared=False,framework="verl"):
    if not 1 <= reconnect_timeout <= 900: raise ValueError('INVALID_RECONNECT_TIMEOUT')
    if (prepare_only and prepared) or (recovery is not None and (prepare_only or prepared)):
        raise ValueError('INVALID_STAGED_TRAINING_MODE')
    # Quota preflight happens before loading the model and is not a reservation.
    quota=manager.request('/quota')
    if quota['pending_runs']>=quota['policy']['max_pending_runs'] or quota['queued_episodes']>=quota['policy']['max_queued_episodes']:
        raise ValueError('WORKSPACE_QUOTA_EXCEEDED')
    # Check the same installed interpreter before registering GPU work. No remote
    # installer, ssh or process manager is involved on the customer's machine.
    adapter = get_framework(framework)
    directory = directory or Path('results')/identifier
    if prepared:
        root = _private_root(directory)
        with _process_lease(root):
            training_id = _load_prepared(manager,root,identifier,run,trainer,mode,name,config,framework)
            adapter.preflight()
            return _launch(manager,root,training_id,mode,reconnect_timeout,framework)
    if not prepare_only:adapter.preflight()
    try:
        staging = {'staged':True} if prepare_only else {}
        root,training_id = prepare(manager,identifier,run,trainer,mode=mode,name=name,directory=directory,config=config,recovery=recovery,framework=framework,**staging)
    except _TrainingCancelled:
        root = Path(directory).expanduser().absolute()
        registered = json.loads((root/'registration.json').read_text())
        return {'training_id':registered['training_id'],'state':'cancelled','directory':str(root)}
    if prepare_only:
        return {'training_id':training_id,'state':'prepared','directory':str(root)}
    with _process_lease(root):
        return _launch(manager,root,training_id,mode,reconnect_timeout,framework)



def _launch(manager,root,training_id,mode,reconnect_timeout,framework):
    """One driver/report/cleanup lifecycle for immediate and staged starts."""
    adapter = get_framework(framework)
    attempt=json.loads((root/'registration.json').read_text())['training_attempt_id']
    prefix = '/local-trainings/'+quote(training_id,safe='')
    jobs._write(root/'launch-intent.json',{'training_id':training_id})
    process = None
    state = 'failed'
    cursor = 0
    latest_metrics = None
    runtime = ExitStack()
    runtime_started = False
    try:
        _check_preparation_status(manager,training_id,attempt)
        environment = None
        if hasattr(adapter, 'local_runtime'):
            runtime_started = True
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
    except _TrainingCancelled:
        state = 'cancelled'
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
        if (runtime_started or process is not None) and hasattr(adapter,'cleanup_local'):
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
        while process is not None:
            page = read_metrics(root,adapter,cursor)
            if page['records']:
                from .training_management import metric_summary
                latest_metrics = metric_summary(max(page['records'],key=lambda r:r['step']),framework)
            if page['next_offset']==cursor or not page['records']: break
            cursor = page['next_offset']
        if latest_metrics is not None:
            observation['metrics'] = latest_metrics
        report(manager,prefix,observation,attempt,reconnect_timeout,None)
        jobs._write(root/'local-outcome.json',{'state':state,'reporting_confirmed':True})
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
    registered=json.loads((previous/'registration.json').read_text())
    intent=json.loads((previous/'registration-intent.json').read_text())
    request=intent['request']
    framework=request.get('framework','verl')
    adapter=get_framework(framework)
    if not hasattr(adapter,'resume_config'): raise ValueError('TRAINING_RECOVERY_NOT_SUPPORTED')
    configuration={k:v for k,v in request.items() if k!='launch_id'}
    outcome_path=previous/'local-outcome.json'
    outcome=json.loads(outcome_path.read_text()) if outcome_path.is_file() else {}
    preparation_failed=(outcome.get('state') in {'failed','cancelled'} and outcome.get('stage')=='preparation'
                        and outcome.get('reporting_confirmed') is True
                        and not (previous/'launch-intent.json').exists()
                        and not (previous/'process.json').exists())
    owner=previous
    if not checkpoint.is_relative_to(previous/'checkpoints'):
        # Preparation can fail before the new attempt has a driver/checkpoint.
        # Only its already-recorded recovery point may be reused, with the same
        # training identity, configuration, committed step and stopped owner.
        recovery=intent.get('recovery') or {}
        if not preparation_failed or recovery.get('checkpoint_path')!=str(checkpoint):
            raise ValueError('CHECKPOINT_OUTSIDE_TRAINING_DIRECTORY')
        owner=checkpoint.parent.parent
        owner_registered=json.loads((owner/'registration.json').read_text())
        owner_request=json.loads((owner/'registration-intent.json').read_text())['request']
        if (checkpoint.parent!=owner/'checkpoints'
                or owner_registered['training_id']!=registered['training_id']
                or recovery.get('configuration')!=configuration
                or {k:v for k,v in owner_request.items() if k!='launch_id'}!=configuration):
            raise ValueError('CHECKPOINT_RECOVERY_IDENTITY_MISMATCH')
    candidates=adapter.checkpoints(owner)['checkpoints']
    selected=next((item for item in candidates if Path(item['path'])==checkpoint),None)
    if selected is None: raise ValueError('CHECKPOINT_NOT_COMMITTED')
    if owner!=previous and selected['step']!=intent['recovery'].get('checkpoint_step'):
        raise ValueError('CHECKPOINT_RECOVERY_STEP_MISMATCH')
    import fcntl
    with ExitStack() as locks:
        for root in sorted({previous,owner}):
            lock=locks.enter_context((root/'process.lock').open('a'))
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            process_record=root/'process.json'
            if not process_record.is_file():
                if root==previous and preparation_failed: continue
                raise ValueError('PREVIOUS_PROCESS_IDENTITY_UNKNOWN')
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
        recovery={'previous_attempt_id':registered['training_attempt_id'],'checkpoint_path':str(checkpoint),
                  'checkpoint_step':selected['step'],'configuration':configuration}
        return start(manager,registered['training_id'],request['run'],request['trainer'],mode=request['mode'],
            name=request.get('name',''),directory=directory,config=config,recovery=recovery,reconnect_timeout=reconnect_timeout,framework=framework)


def read_metrics(root, adapter, cursor):
    if hasattr(adapter, "refresh_metrics"):
        adapter.refresh_metrics(root)
    return jobs.read_output(root, "metrics.jsonl", offset=cursor, limit=100)
