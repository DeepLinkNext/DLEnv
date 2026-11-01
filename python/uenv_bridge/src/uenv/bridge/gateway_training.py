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
        frozen = self.run_spec(run_id)
        self._load_training_schemas(frozen, task['dataset'])
        return {'run_spec':frozen,'observation_plan':self.observation_plan(run_id)}

    def _load_training_schemas(self, run, dataset):
        from .gateway_hub import GatewayHubClient
        from uenv.sdk.component_registry import Publications, run_catalog
        hub = GatewayHubClient(self)
        # Resolve immutable schemas through the existing public Web transport.
        # The data manifest identifies its package; its private execution index
        # stays on the platform and is never needed by the training consumer.
        selected = {**run, 'dataset_package':hub.data(dataset)['dataset_package']}
        metadata = run_catalog(Publications(hub), selected, [], {})
        for extension in metadata['schemas']:
            self.registry.register(extension)
        self.registry.validate('RunSpec', run)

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
