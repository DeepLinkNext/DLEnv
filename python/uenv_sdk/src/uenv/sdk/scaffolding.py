"""Local author starter projects using the public SDK component contracts."""
from pathlib import Path


_PROJECT = '''[build-system]
requires = ["setuptools>=82,<83"]
build-backend = "setuptools.build_meta"

[project]
name = "uenv-custom-{kind}"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["uenv-sdk>=0.1.1,<0.2"]

[tool.setuptools.packages.find]
where = ["src"]
'''

_DATASET = {
    'code/package.yaml': '''id: my-dataset
version: 0.1.0
entrypoints:
  dataset_adapter: custom_dataset.dataset:Adapter
  environment: custom_dataset.dataset:DatasetEnvironment
  scorer: custom_dataset.dataset:DatasetScorer
models:
  input: custom_dataset.dataset:Input
  private_data: custom_dataset.dataset:PrivateData
internet_access: false
required_capabilities: []
''',
    'code/src/custom_dataset/__init__.py': '',
    'code/src/custom_dataset/dataset.py': '''from uenv.sdk import (
    DatasetAdapter, Environment, Observation, PreparedSample, Scorer,
    ScoreInput, ScoreResult, TaskSpec, UEnvModel,
)


class Input(UEnvModel):
    instruction: str


class PrivateData(UEnvModel):
    answer: str


class Adapter(DatasetAdapter):
    def normalize(self, row: dict) -> PreparedSample:
        # TODO: convert one source row into sample_id, Input and PrivateData.
        raise NotImplementedError("Implement Adapter.normalize")


class DatasetEnvironment(Environment):
    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # Extend this for tasks that need a workspace or other environment state.
        return Observation(content=task.input.instruction)


class DatasetScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        # TODO: grade the answer against the private reference.
        raise NotImplementedError("Implement DatasetScorer.score")
''',
    'data/dataset.yaml': '''id: my-dataset
splits:
  - split: test
    files: [source.jsonl]
''',
    'data/source.jsonl': '',
}

_AGENT = {
    'agent.yaml': '''id: my-agent
version: 0.1.0
entrypoints:
  agent: custom_agent.agent:CustomAgent
required_tool_names: []
''',
    'src/custom_agent/__init__.py': '',
    'src/custom_agent/agent.py': '''from uenv.sdk import AgentRunner


class CustomAgent(AgentRunner):
    async def run(self, context) -> list[dict]:
        # TODO: use context.observation, context.generate and context.tools,
        # then return the final answer as SDK content blocks.
        raise NotImplementedError("Implement CustomAgent.run")
''',
}

_TOOLS = {
    'tools.yaml': '''id: my-tools
version: 0.1.0
entrypoints:
  tools: custom_tools.tools
''',
    'src/custom_tools/__init__.py': '',
    'src/custom_tools/tools.py': '''from uenv.sdk import Observation
from uenv.sdk.tools import tool


@tool(side_effect="read_only")
def custom_tool(text: str) -> Observation:
    """Describe what this tool does, so an agent can choose when to call it."""
    # TODO: implement the tool and return an Observation.
    raise NotImplementedError("Implement custom_tool")
''',
}


def initialize_project(kind, directory='.'):
    """Write a starter without network access or overwriting existing files."""
    files = dict({'dataset': _DATASET, 'agent': _AGENT, 'tools': _TOOLS}[kind])
    code = 'code/' if kind == 'dataset' else ''
    files[code + 'pyproject.toml'] = _PROJECT.format(kind=kind)
    chapter = {'dataset': 'custom-dataset', 'agent': 'custom-agent', 'tools': 'custom-tool'}[kind]
    files['README.md'] = (
        '# Custom UEnv ' + kind + '\n\n'
        'Fill in the TODO methods and edit the ID and version in the YAML declaration.\n'
        'This is an unfinished starter, not a runnable task.\n'
        + ('Add your data to data/source.jsonl and adjust data/dataset.yaml.\n' if kind == 'dataset' else '')
        + '\nManual: https://uenv.io/docs/?page=' + chapter + '\n\n'
        'After completing the implementation:\n\n```sh\n'
        'uenv package publish ' + ('./code' if kind == 'dataset' else '.') + ' --output component.json\n'
        + ('uenv data publish ./data --package component.json\n' if kind == 'dataset' else '')
        + '```\n'
    )
    root = Path(directory).resolve()
    conflicts = [name for name in files if (root / name).exists()]
    if conflicts:
        raise FileExistsError('Existing files: ' + ', '.join(conflicts))
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(content)
    return {'directory': str(root), 'files': sorted(files)}
