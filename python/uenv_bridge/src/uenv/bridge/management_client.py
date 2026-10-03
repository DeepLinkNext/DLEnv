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

    def register_run(self, registration):
        return self._call("RegisterRun", pb.ManagedRunRegistration, registration)

    def register_training(self, registration):
        return self._call("RegisterTraining", pb.TrainingRegistration, registration)

    def get(self, kind, identifier):
        return self._call("GetRecord", pb.ManagedQuery, {"kind": kind, "id": identifier})

    def stop(self, kind, identifier):
        return self._call("RequestStop", pb.ManagedQuery, {"kind": kind, "id": identifier})

    def claim(self, kind, identifier, owner):
        return self._call("Claim", pb.ManagementClaim, {"target": {"kind": kind, "id": identifier}, "owner": owner})

    def observe(self, observation):
        return self._call("Observe", pb.ManagementObservation, observation)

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
