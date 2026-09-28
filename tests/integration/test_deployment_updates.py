"""Opt-in real systemd deployment updates from a complete test release.

UENV_UPDATE_TEST_RELEASE selects a local archive. UENV_TEST_DEV_UPDATE=1 also
builds current source and upgrades this isolated installation. No model tasks run.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid

import yaml
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from deploy.installer.release import release_directory
from deploy.installer.topology import load_cluster,effective_configs
from deploy.installer.cluster import execute,node_command,publication_command
import deploy.installer.node as deploy


@unittest.skipUnless(os.environ.get("UENV_UPDATE_TEST_RELEASE"),"Requires a complete isolated test release and root")
class DeploymentUpdateIntegration(unittest.TestCase):
    def test_update_configuration_and_developer_release(self):
        self.assertEqual(os.geteuid(),0)
        archive=Path(os.environ["UENV_UPDATE_TEST_RELEASE"])
        with tempfile.TemporaryDirectory(prefix="uenv-update-test-") as temp:
            base=Path(temp);base.chmod(0o755)
            home=base / "installation";authored=base / "authored"
            name="upd" + uuid.uuid4().hex[:6]
            units=deploy.unit_names(name + "-local",roles=["hub","server","worker"])
            configs={role:yaml.safe_load((ROOT / "deploy/config" / (role + ".yaml")).read_text()) for role in units}
            sockets=[socket.socket() for _ in range(4)]
            try:
                for sock in sockets:sock.bind(("127.0.0.1",0))
                ports=[sock.getsockname()[1] for sock in sockets]
            finally:
                for sock in sockets:sock.close()
            configs["hub"]["server"]["port"]=ports[0]
            configs["server"]["listen"]=f"127.0.0.1:{ports[1]}"
            configs["server"]["metrics"]["listen"]=f"127.0.0.1:{ports[3]}"
            configs["worker"]["listen"]=f"127.0.0.1:{ports[2]}"
            configs["worker"]["resource_capacity"]={"cpu_cores":1,"memory_bytes":512*2**20,"disk_bytes":64*2**20,"process_limit":256}
            authored.mkdir()
            def write_configs():
                for role,value in configs.items():(authored / (role + ".yaml")).write_text(yaml.safe_dump(value))
            write_configs()
            topology=authored / "cluster.yaml"
            topology.write_text(yaml.safe_dump({"name":name,"release":str(archive),"install_dir":str(home),"tls":{"mode":"disabled"},
                "hosts":{"local":{"connection":"local","configs":{r:r+".yaml" for r in units}}}}))
            def pids():
                return {r:subprocess.check_output(["systemctl","show",u,"--property=MainPID","--value"],text=True).strip() for r,u in units.items()}
            state_dir=base / "controller";state_dir.mkdir()
            evidence={}
            try:
                with release_directory(archive) as release:
                    cluster=load_cluster(topology,release);node=cluster.nodes[0]
                    staged=base / "node";(staged / "config").mkdir(parents=True)
                    for role,value in effective_configs(cluster,node).items():
                        (staged / "config" / (role + ".yaml")).write_text(yaml.safe_dump(value))
                    # This isolated legacy-style installation must not claim the host-wide
                    # /usr/local/bin/uenv command, which may belong to another deployment.
                    (staged / "config/node.json").write_text(json.dumps({"endpoints":{r:cluster.endpoint(r) for r in ("hub","server")}, "client":None}))
                    for phase in ("prepare","hub","server","worker","complete"):
                        command=node_command(node,str(staged),cluster,phase=phase)
                        command=[str(release / "install.sh") if x==str(staged / "release/install.sh") else str(release) if x==str(staged / "release") else x for x in command]
                        subprocess.run(command,check=True,stdout=subprocess.DEVNULL)
                        if phase == "hub":
                            subprocess.run(publication_command(node,cluster),input=json.dumps(node.configs["worker"]["components"]),text=True,check=True,stdout=subprocess.DEVNULL)
                    def apply():return execute(load_cluster(topology,release),release,state_dir,interactive=False)
                    evidence["initial"]=pids();apply();self.assertEqual(pids(),evidence["initial"])
                    configs["worker"]["capacity"]=2
                    configs["worker"]["components"]["tools"]=[]
                    write_configs();apply();evidence["worker"]=pids()
                    self.assertNotEqual(evidence["worker"]["worker"],evidence["initial"]["worker"])
                    self.assertEqual(evidence["worker"]["server"],evidence["initial"]["server"])
                    self.assertEqual(evidence["worker"]["hub"],evidence["initial"]["hub"])
                    configs["hub"]["rate_limit"]["burst"]=250
                    write_configs();apply();evidence["hub"]=pids()
                    self.assertNotEqual(evidence["hub"]["hub"],evidence["worker"]["hub"])
                    self.assertEqual(evidence["hub"]["worker"],evidence["worker"]["worker"])
                    configs["server"]["queue_capacity"]=1500
                    write_configs();apply();evidence["server"]=pids()
                    self.assertNotEqual(evidence["server"]["server"],evidence["hub"]["server"])
                    self.assertNotEqual(evidence["server"]["worker"],evidence["hub"]["worker"])
                    self.assertEqual(evidence["server"]["hub"],evidence["hub"]["hub"])
                    apply();self.assertEqual(pids(),evidence["server"])
                    configs["worker"]["capacity"]=-1;write_configs()
                    with self.assertRaises(RuntimeError):apply()
                    self.assertEqual(pids(),evidence["server"])
                    configs["worker"]["capacity"]=2;write_configs()
                    apply()
                # The extracted build input is gone. Only the real installed
                # release may supply reusable interpreter/launcher material.
                state=deploy.read(home / "deployment-state.json")
                before_release=state["active"]["release"]
                marker=home / "credentials/model-credentials.json"
                marker.write_text('{"test":"preserved-no-real-key"}')
                if os.environ.get("UENV_TEST_DEV_UPDATE"):
                    subprocess.run([sys.executable,ROOT / "scripts/update_dev.py","--prefix",home,"--output",base / "dev-release","--yes"],check=True)
                    state=deploy.read(home / "deployment-state.json")
                    self.assertNotEqual(state["active"]["release"],before_release)
                    self.assertEqual(marker.read_text(),'{"test":"preserved-no-real-key"}')
                    self.assertEqual(yaml.safe_load((home / "config/worker.yaml").read_text())["capacity"],2)
                    evidence["developer_upgrade"]=pids()
                    deploy.check_services(home,state)
                print("REAL_UPDATE_EVIDENCE=" + json.dumps(evidence),flush=True)
            finally:
                if sys.exc_info()[0] is not None:
                    for unit in units.values():
                        subprocess.run(["journalctl","--no-pager","-u",unit,"-n","12"],check=False)
                state_path=home / "deployment-state.json"
                if state_path.exists():
                    state=deploy.read(state_path)
                    # Stop/remove only the randomly named units recorded by this
                    # test's installer; never touch any other deployment.
                    for role,unit in units.items():
                        if unit in state.get("unit_hashes",{}):
                            path=deploy.UNIT_DIRECTORY / unit
                            self.assertEqual(deploy.file_digest(path),state["unit_hashes"][unit])
                            subprocess.run(["systemctl","stop",unit],check=True)
                            subprocess.run(["systemctl","disable",unit],check=True,stderr=subprocess.DEVNULL)
                            path.unlink()
                    subprocess.run(["systemctl","daemon-reload"],check=True)
                    for role in ("hub","server"):
                        subprocess.run(["userdel","uenv-" + name + "-local-" + role],check=False,stderr=subprocess.DEVNULL)

if __name__ == "__main__":unittest.main()
