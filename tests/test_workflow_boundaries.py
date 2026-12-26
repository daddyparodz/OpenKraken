"""Verify publisher containment without executing any publisher steps."""
import copy
from pathlib import Path
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'

class UniqueLoader(yaml.BaseLoader):
    pass

def mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError('duplicate YAML key: ' + key)
        result[key] = loader.construct_object(value_node, deep=deep)
    return result

UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)

def parse(text):
    return yaml.load(text, Loader=UniqueLoader)

def verify(document):
    for job in document['jobs'].values():
        assert job['if'] == '${{ false }}', 'publisher must remain inactive'
        if 'uses' in job:
            assert job['uses'] == './.github/workflows/apt-repo.yml'
            continue
        assert job['runs-on'] == ['self-hosted', 'Linux', 'X64']
        assert job['container'] == 'ubuntu:24.04'

PUBLISHERS = ['release.yml', 'apt-repo.yml']

class WorkflowBoundaryTests(unittest.TestCase):
    def test_publisher_containment(self):
        for name in PUBLISHERS:
            with self.subTest(workflow=name):
                document = parse((WORKFLOWS / name).read_text(encoding='utf-8'))
                verify(document)

    def test_rejects_activation_and_execution_drift(self):
        for name in PUBLISHERS:
            original = parse((WORKFLOWS / name).read_text(encoding='utf-8'))
            for key, job in original['jobs'].items():
                changed = copy.deepcopy(original)
                changed['jobs'][key]['if'] = '${{ true }}'
                with self.subTest(workflow=name, job=key, mutation='activation'):
                    with self.assertRaises(AssertionError):
                        verify(changed)
                if 'uses' not in job:
                    for field, value in [('runs-on', 'ubuntu-latest'), ('container', '')]:
                        changed = copy.deepcopy(original)
                        changed['jobs'][key][field] = value
                        with self.subTest(workflow=name, job=key, mutation=field):
                            with self.assertRaises(AssertionError):
                                verify(changed)

    def test_duplicate_keys_are_rejected(self):
        with self.assertRaises(ValueError):
            parse('jobs: {}\njobs: {}\n')

    def test_all_workflows_and_embedded_shell_parse(self):
        for path in sorted(WORKFLOWS.glob('*.yml')):
            document = parse(path.read_text(encoding='utf-8'))
            for job in document['jobs'].values():
                for step in job.get('steps', []):
                    if 'run' in step:
                        with self.subTest(workflow=path.name, step=step.get('name')):
                            subprocess.run(['bash', '-n'], input=step['run'].encode(),
                                           check=True, capture_output=True, timeout=10)

if __name__ == '__main__':
    unittest.main()
