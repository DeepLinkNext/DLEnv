"""Training transport adapter: original result validation, only Web HTTP access."""
from copy import deepcopy
from uuid import uuid4
from .management_gateway import ManagementGatewayClient
from .client import UEnvClient
from .result_reader import ResultReader


class GatewayTrainingClient(ManagementGatewayClient):
    def __init__(self, connection, *, session_id, training_id, training_attempt_id=None):
        super().__init__(connection.management,token_file=connection.management_token_file)
        self.session_id, self.training_id = session_id, training_id
        self.training_attempt_id = training_attempt_id
        self.operation = None

    def submit_training(self, run, samples, *, seed=0, stop_event=None):
        if len(samples)!=1 or set(samples[0]) != {'task'}:
            raise ValueError('ONE_PUBLIC_TRAINING_TASK_REQUIRED')
        task = samples[0]['task']
        authored = deepcopy(run); authored.pop('run_id',None)
        authored['dataset'] = {**task['dataset'],'sample_ids':[task['sample_id']]}
        self.operation = self.submit_run(authored,identifier=uuid4().hex,seed=seed,
            model_session_id=self.session_id,training_id=self.training_id,training_attempt_id=self.training_attempt_id)
        run_id = self.wait_submission(self.operation,stop_event=stop_event)
        plan = self.observation_plan(run_id)
        from .evaluation import wait_for_initial_run
        wait_for_initial_run(self,plan['registration'],plan['total_timeout_ms'],None,stop_event=stop_event)
        return {'run_spec':self.run_spec(run_id),'observation_plan':plan}

    def iter_results(self, prepared, *, timeout=600,poll_interval=0.2,stop_event=None):
        reader = ResultReader(self,None,timeout=timeout,poll_interval=poll_interval,
            stop_event=stop_event,observation_plan=prepared['observation_plan'])
        reader.activate(reader.pending)
        for result in reader:
            if self.training_attempt_id is not None:
                from urllib.parse import quote
                record=self.request('/local-trainings/'+quote(self.training_id,safe=''))
                if record.get('current_attempt_id')!=self.training_attempt_id or record['stop_requested']:
                    raise ValueError('STALE_TRAINING_ATTEMPT')
            yield result

    training_results = UEnvClient.training_results

    def cancel_training_batch(self, prepared):
        if prepared is not None:
            return self.management.stop('run',prepared['run_spec']['run_id'])
        if self.operation is not None:
            # Acknowledged intent already reserves a stable run ID. A stop before
            # registration may return 404; propagate it instead of claiming success.
            return self.management.stop('run',self.operation['run_id'])

    def close(self):
        pass
