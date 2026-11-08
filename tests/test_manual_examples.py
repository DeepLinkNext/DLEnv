"""Exercise small regression fixtures against real package builders and public schemas.

Set UENV_SERVICE_BIN_DIR to matching built services for isolated Hub coverage.
Tests publish only to their own temporary Hub; no production service or model is used.
"""
from argparse import Namespace
from copy import deepcopy
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
import unittest

from uenv.sdk.data_publication import build_dataset_release, dataset_catalog
from uenv.sdk.data_preparation import normalize_rows, validate_bound_sample, validate_dataset_releases
from uenv.sdk.package_loader import load_package, load_yaml
from uenv.sdk.package_release import build_release, package_catalog, merge_catalogs
from uenv.sdk.run_config import prepare_run
from uenv.bridge.client import resolve_hub_run

ROOT=Path(__file__).resolve().parents[1]
EXAMPLES=ROOT/'tests/fixtures/manual_examples'


def module(path):
    spec=importlib.util.spec_from_file_location(path.stem,path)
    value=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def normalized_pro_fixture(package, identity, row, output, image):
    """Normalize original demo materials; this is not official V2 loading/scoring."""
    loaded = load_package(package)
    from swe_pro.v2_materials import DATASET_REVISION, FILES, SOURCE_COMMIT

    # Reuse the tiny repository's real hidden patch and test names. The V2
    # verifier/image fields below are explicit publication-only placeholders;
    # accidental verifier execution must fail, never fabricate a passing score.
    script = "#!/bin/sh\n# Synthetic publication fixture, not an official verifier.\nexit 1\n"
    materials = {
        "test_patch": row["test_patch"],
        "verifier_script": script,
        "test_script": script,
        "test_parser": "raise RuntimeError('synthetic publication fixture is not a verifier')\n",
        "verifier_config": json.dumps({
            "fail_to_pass": row["FAIL_TO_PASS"],
            "pass_to_pass": row["PASS_TO_PASS"],
            "selected_test_files_to_run": ["test_calc.py"],
        }),
    }
    original = {key: row[key] for key in (
        "instance_id", "repo", "base_commit", "problem_statement", "FAIL_TO_PASS", "PASS_TO_PASS"
    )}
    original.update(materials, dataset_format="swe-pro-v2", source_commit=SOURCE_COMMIT,
                    dataset_revision=DATASET_REVISION, repo_source_path="/testbed",
                    runtime={"image": image},
                    verifier_hashes={filename: hashlib.sha256(materials[key].encode()).hexdigest()
                                     for key, filename in FILES.items()})
    attachments = output / "attachments"
    attachments.mkdir()
    paths = {}

    def upload(path, *, media_type):
        content = Path(path).read_bytes()
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        target = attachments / digest.removeprefix("sha256:")
        target.write_bytes(content)
        paths[digest] = target
        return {"uri": "uenv-hub-file://" + digest, "digest": digest,
                "size_bytes": len(content), "media_type": media_type}

    samples = list(normalize_rows(loaded, identity, [original], upload_file=upload))
    source = output / "normalized.jsonl"
    source.write_text("".join(json.dumps(sample, ensure_ascii=False) + "\n" for sample in samples))
    return source, tuple(paths.values())


class ManualExamplesTests(unittest.TestCase):
    def test_tutorial_code_and_data_directories_publish_independently(self):
        from tests.dataset_fixtures import publication_hub
        binary = Path(os.environ.get('UENV_SERVICE_BIN_DIR', ROOT/'target/debug'))/'uenv-hub'
        if not binary.is_file():
            self.skipTest('Requires actual Hub binary')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            code = root/'code_package'
            data = root/'data_package'
            shutil.copytree(ROOT/'examples/tutorial_qa/code_package', code)
            shutil.copytree(ROOT/'examples/tutorial_qa/data_package', data)
            reference = root/'package.json'
            cli = [sys.executable, '-m', 'uenv.bridge.commands']
            with publication_hub(root, binary) as hub:
                component = json.loads(subprocess.check_output(cli + [
                    'package', 'publish', str(code), '--output', str(reference),
                    '--hub', hub.origin.geturl()], text=True))
                self.assertEqual(component['id'], 'datasets/tutorial-qa')
                self.assertEqual(json.loads(reference.read_bytes()), component)
                # Data publication must use the published wheel, not author source.
                shutil.rmtree(code)
                published = json.loads(subprocess.check_output(cli + [
                    'data', 'publish', str(data), '--package', str(reference),
                    '--hub', hub.origin.geturl()], text=True))
                self.assertEqual(len(published), 1)
                self.assertEqual(published[0]['package'], component)
                dataset = published[0]['data']['dataset']
                self.assertEqual((dataset['id'], dataset['split']), ('tutorial-qa', 'test'))
                samples = list(hub.iter_samples(dataset))
                self.assertEqual(len(samples), 1)
                self.assertEqual(samples[0]['task']['sample_id'], 'qa-1')
                self.assertEqual(samples[0]['private_data']['data']['answer'], '巴黎')
                installed, identity = hub.install_package(component, root/'installed')
                result = subprocess.check_output([sys.executable, '-c',
                    "import json,sys; from uenv.sdk.package_release import load_release; "
                    "p=load_release(sys.argv[1],json.loads(sys.argv[2])); "
                    "r=p['adapter']().normalize({'id':'fresh','prompt':'Question','expected':'Answer'}); "
                    "assert r.sample_id=='fresh' and r.private_data.answer=='Answer'; "
                    "assert type(r.input).__name__=='TutorialInput'; "
                    "assert type(r.private_data).__name__=='TutorialPrivateData'",
                    str(installed), json.dumps(identity)], text=True)

    def test_every_fixture_covers_three_contract_purposes(self):
        packages={p.parent.name for p in (ROOT/'packages/datasets').glob('*/package.yaml')}
        examples={p.parent.name for p in (EXAMPLES/'datasets').glob('*/dataset-ref.json')}
        self.assertEqual(examples,packages|{'tutorial_qa'})
        for name in examples:
            example=EXAMPLES/'datasets'/name
            identity=load_yaml(example/'dataset-ref.json')
            for config,purpose in [('evaluation','evaluation'),('collection','trajectory_collection'),('train','training')]:
                with self.subTest(name=name,config=config):
                    configured=load_yaml(example/(config+'.yaml'))
                    self.assertEqual(configured['purpose'],purpose)
                    self.assertEqual(configured['dataset'],identity)
                    self.assertNotIn('dataset_package',configured)
            self.assertFalse((example/'selection.yaml').exists())

    def test_publication_samples_configs_and_training_contract(self):
        from uenv.sdk.component_registry import builtin_backends
        hub_binary=Path(os.environ.get('UENV_SERVICE_BIN_DIR', ROOT/'target/debug'))/'uenv-hub'
        if not hub_binary.is_file():
            self.skipTest('Build uenv-hub or set UENV_SERVICE_BIN_DIR for publication tests')
        backends=builtin_backends()
        configure=module(ROOT/'examples/scripts/configure_dataset.py').configure
        swe=module(EXAMPLES/'scripts/make_swe_demo.py').create
        from uenv.bridge.integrations.verl.sampling import validate_run as validate_training
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            from tests.dataset_fixtures import publication_hub, registry_transport_fixture
            from uenv.sdk.data_publication import publish_dataset_release
            registry = root / 'registry-transport-fixture'
            image = registry_transport_fixture(registry)
            # Real Hub publication with the existing deterministic Registry
            # transport double; this does not validate a runnable Docker image.
            with patch.dict(os.environ, {'PATH': str(registry) + os.pathsep + os.environ['PATH']}), publication_hub(root, hub_binary) as hub, patch("uenv.bridge.client_settings.load_client_settings", return_value=Namespace(hub=hub.origin.geturl(), server="http://localhost:1")):
                agent=build_release(ROOT/'packages/agents/plain_agent',root/'agent')
                agent_index=package_catalog(root/'agent',agent)
                hub.publish_package(root/'agent',agent)
                for example in sorted((EXAMPLES/'datasets').iterdir()):
                    if not example.is_dir():continue
                    with self.subTest(dataset=example.name):
                        name=example.name
                        package=ROOT/'examples/tutorial_qa/code_package' if name=='tutorial_qa' else ROOT/'packages/datasets'/name
                        source=ROOT/'examples/tutorial_qa/data_package/source.jsonl' if name=='tutorial_qa' else example/'source.jsonl'
                        artifacts=()
                        if name.startswith('swe_'):
                            generated=root/(name+'-source')
                            row=swe(generated,name[4:]);source=generated/'source.jsonl'
                            artifacts=(generated/'repository.tar',)
                            self.assertEqual(row['base_commit'],subprocess.check_output(['git','rev-parse','HEAD'],cwd=generated/'repository',text=True).strip())
                            self.assertEqual(row['runtime_assets'][0]['digest'],'sha256:'+hashlib.sha256(artifacts[0].read_bytes()).hexdigest())
                            hidden=generated/'hidden.patch';hidden.write_text(row['test_patch'])
                            subprocess.run(['git','apply',str(hidden)],cwd=generated/'repository',check=True)
                            failed=subprocess.run([sys.executable,'-B','-c','from test_calc import test_add; test_add()'],cwd=generated/'repository',capture_output=True)
                            self.assertNotEqual(failed.returncode,0)
                            subprocess.run(['git','apply',str(generated/'expected.patch')],cwd=generated/'repository',check=True)
                            # Run the exact assertion independently of pytest installation.
                            subprocess.run([sys.executable,'-B','-c','from test_calc import test_add; test_add()'],cwd=generated/'repository',check=True)
                        identity=load_yaml(example/'dataset-ref.json')
                        normalized = name == 'swe_pro'
                        if normalized:
                            # The official source loader must continue rejecting
                            # original JSONL. Test synthetic publication through
                            # the public standardized-input path after the real
                            # Adapter normalizes V2-shaped demo materials.
                            with self.assertRaisesRegex(ValueError, 'SWE_PRO_V2_PARQUET_HASH_MISMATCH'):
                                list(load_package(package)['adapter'].read_rows(source))
                            source, artifacts = normalized_pro_fixture(package, identity, row, generated, image)
                        release=build_dataset_release(package,identity,source,root/name,normalized=normalized,artifact_files=artifacts)
                        index=merge_catalogs(backends,agent_index,dataset_catalog(root/name))
                        samples=[json.loads(line) for line in (root/name/'samples.jsonl').read_text().splitlines()]
                        source_count=sum(bool(line.strip()) for line in source.read_text().splitlines())
                        self.assertEqual(len(samples),source_count)
                        snapshots=validate_dataset_releases([release])
                        for sample in samples:
                            validate_bound_sample(sample,release['manifest']['dataset_package'],snapshots)
                            self.assertIn('private_data',sample)
                        if name in ('gsm8k','olymmath','pubmedqa','scitab'):
                            answers={'gsm8k':['#### 5','#### 3'],'olymmath':[r'\boxed{5}'],'pubmedqa':['yes'],'scitab':['supports']}
                            score=getattr(importlib.import_module(name+'.scorer'),'score_'+name)
                            for answer,sample in zip(answers[name],samples,strict=True):
                                self.assertEqual(score(answer,sample['private_data']['data']).reward,1)
                        # Build and publish use the same deterministic package identity.
                        again=build_dataset_release(package,identity,source,root/(name+'-again'),normalized=normalized,artifact_files=artifacts)
                        self.assertEqual(release,again)
                        publish_dataset_release(hub, root/name)
                        args=Namespace(example=example,output=root/(name+'-experiment'),model_endpoint='http://127.0.0.1:9000/v1',model_id='example-model',credential_ref='',training_endpoint='http://127.0.0.1:9001/v1',training_credential_ref='training-model',backend='process',image=None)
                        configure(args)
                        for purpose in ('evaluation','collection','train'):
                            configured=load_yaml(args.output/'config'/(purpose+'.yaml'))
                            self.assertIn('dataset',configured)
                            self.assertNotIn('dataset_package',configured)
                            resolved,_=resolve_hub_run(configured,hub)
                            if purpose=='train':validate_training(resolved)
                        self.assertFalse((args.output/'config/selection.yaml').exists())
                        with self.assertRaises(FileExistsError):configure(args)
                        args.output=root/(name+'-docker');args.backend='docker';args.image='unfixed:latest'
                        with self.assertRaisesRegex(ValueError, r'runtime\.image must contain a fixed @sha256: digest'):
                            configure(args)
                        self.assertFalse(args.output.exists())

                        # Synthetic image digest is confined to this offline schema test.
                        args.image='example.invalid/task@sha256:'+'a'*64
                        configure(args)

    def test_dscodebench_example_scores_the_declared_reference(self):
        from tests.test_dscodebench_scoring import DscodebenchScoringTests
        row=json.loads((EXAMPLES/'datasets/dscodebench/source.jsonl').read_text())
        result=DscodebenchScoringTests().evaluate(row['ground_truth_code'],row['test_script'],row['ground_truth_code'])
        self.assertTrue(result['passed'],result)
        self.assertEqual(result['tests_passed'],3)

    def test_swe_generator_preserves_existing_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp);(path/'keep').write_text('original')
            with self.assertRaises(FileExistsError):module(EXAMPLES/'scripts/make_swe_demo.py').create(path,'lite')
            self.assertEqual((path/'keep').read_text(),'original')

    def test_configure_rejects_stale_template_dataset_sources(self):
        configure=module(ROOT/'examples/scripts/configure_dataset.py').configure
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for problem in ('dataset_package','different_dataset'):
                with self.subTest(problem=problem):
                    example=root/problem
                    shutil.copytree(EXAMPLES/'datasets/gsm8k',example)
                    run=load_yaml(example/'evaluation.yaml')
                    if problem=='dataset_package':
                        run['dataset_package']={'id':'datasets/gsm8k','version':'old'}
                    else:
                        run['dataset']={**run['dataset'],'revision':'different'}
                    import yaml
                    (example/'evaluation.yaml').write_text(yaml.safe_dump(run,sort_keys=False))
                    args=Namespace(example=example,output=root/(problem+'-out'),
                        model_endpoint='http://127.0.0.1:9000/v1',model_id='model',credential_ref='',
                        training_endpoint='http://127.0.0.1:9001/v1',training_credential_ref='training-model',
                        backend='process',image=None)
                    with self.assertRaisesRegex(ValueError,'dataset'):
                        configure(args)
                    self.assertFalse(args.output.exists())


if __name__=='__main__':unittest.main()
