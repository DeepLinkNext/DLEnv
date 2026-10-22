"""Typed Server management transport, shared by HTTP, CLI and training samplers."""
from uenv.v1 import management_pb2 as pb, management_pb2_grpc
from .wire import encode, decode


class RunManagementClient:
    def __init__(self, client):
        self.client = client
        self.stub = management_pb2_grpc.RunManagementServiceStub(client.channel)

    def _call(self, method, message, value):
        return decode(getattr(self.stub, method)(
            encode(value, message, self.client.registry), timeout=self.client.rpc_timeout),
            self.client.registry)

    def warm_resources(self, request):
        return self._call("WarmResources", pb.ResourceWarmupRequest, request)

    def warmup_status(self, intent_id):
        return self._call("GetWarmup", pb.ResourceWarmupQuery, {"intent_id": intent_id})

    def register_run(self, registration):
        return self._call("RegisterRun", pb.ManagedRunRegistration, registration)

    def register_training(self, registration):
        return self._call("RegisterTraining", pb.TrainingRegistration, registration)

    def get(self, kind, identifier):
        return self._call("GetRecord", pb.ManagedQuery, {"kind": kind, "id": identifier})

    def stop(self, kind, identifier, *, training_attempt_id=None):
        return self._call("RequestStop", pb.ManagedQuery, {"kind": kind, "id": identifier,
            **({"expected_training_attempt_id":training_attempt_id} if training_attempt_id else {})})

    def claim(self, kind, identifier, owner, *, training_attempt_id=None):
        return self._call("Claim", pb.ManagementClaim, {"target": {"kind": kind, "id": identifier}, "owner": owner, **({"training_attempt_id":training_attempt_id} if training_attempt_id else {})})

    def observe(self, observation):
        return self._call("Observe", pb.ManagementObservation, observation)

    def workspace_quota(self, workspace_id, policy=None):
        return self._call("WorkspaceQuota", pb.WorkspaceQuotaRequest, {"workspace_id":workspace_id, **({"policy":policy} if policy is not None else {})})

    def begin_training_attempt(self, request):
        return self._call("BeginTrainingAttempt", pb.TrainingAttemptRequest, request)

    def catalog(self, *, offset=0, limit=20, sort="newest", **filters):
        return self._call("ListCatalog", pb.RunCatalogQuery,
                          {"offset": offset, "limit": limit, "sort": sort, **filters})


def run_registration(prepared, *, name="", training_id=None):
    """Use only prepared, validated identities; never infer datasets from a name."""
    spec = prepared["run_spec"]
    datasets = []
    for episode in prepared["episodes"]:
        dataset = episode["task"]["dataset"]
        if dataset not in datasets:
            datasets.append(dataset)
    return {"run_id": spec["run_id"], "name": name, "purpose": spec["purpose"],
            "dataset_package": spec["dataset_package"], "datasets": datasets,
            "planned_episodes": len(prepared["episodes"]),
            **({"training_id": training_id} if training_id else {})}


def observation_plan(prepared, *, name="", ownership=None):
    """Project identities only; input and private scoring files stay at Web."""
    spec = prepared["run_spec"]
    return {"registration": {**run_registration(prepared, name=name), **(ownership or {})},
            "episodes": [{"episode_id": e["episode_id"], "sample_id": e["task"]["sample_id"],
                          "dataset": e["task"]["dataset"]} for e in prepared["episodes"]],
            "scoring_enabled": spec["scoring"]["enabled"],
            "total_timeout_ms": spec["limits"]["total_timeout_ms"]}


def validate_observation_plan(registry, plan):
    registry.validate("RunObservationPlan", plan)
    registration = plan["registration"]
    episodes = plan["episodes"]
    datasets = []
    for episode in episodes:
        if episode["dataset"] not in datasets:
            datasets.append(episode["dataset"])
    if (len({e["episode_id"] for e in episodes}) != len(episodes)
            or len(episodes) != registration["planned_episodes"] or datasets != registration["datasets"]):
        raise ValueError("RUN_OBSERVATION_IDENTITY_MISMATCH")
