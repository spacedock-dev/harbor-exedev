"""Stock Harbor must find the external provider from its import path, without VM I/O."""
import pytest
from harbor.environments.factory import EnvironmentFactory
from harbor.models.task.config import EnvironmentConfig as TaskEnvironment
from harbor.models.trial.config import EnvironmentConfig as TrialEnvironment
from harbor.models.trial.paths import TrialPaths

PLUGIN = "harbor_exedev:ExeDevEnvironment"
IMAGE = "registry.example/author@sha256:" + "1" * 64


@pytest.mark.parametrize("options", [{}, {"source_vm": "example-template", "destination_pool": "p2"}])
def test_stock_import_factory_roundtrip(tmp_path, options):
    from harbor_exedev import ExeDevEnvironment
    cfg = TrialEnvironment.model_validate_json(TrialEnvironment(import_path=PLUGIN, kwargs=options).model_dump_json())
    EnvironmentFactory.validate_options(cfg)
    env = EnvironmentFactory.create_environment_from_config(
        cfg, environment_dir=tmp_path / "environment", environment_name="example", session_id="contract-a__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "contract-a"), task_env_config=TaskEnvironment(docker_image=IMAGE))
    assert type(env) is ExeDevEnvironment


@pytest.mark.parametrize("bad", [{"source_vm": 3}, {"readiness_timeout_sec": -1}, {"no_such_option": 1}])
def test_stock_preflight_rejects_bad_options(bad):
    with pytest.raises(ValueError):
        EnvironmentFactory.validate_options(TrialEnvironment(import_path=PLUGIN, kwargs=bad))
