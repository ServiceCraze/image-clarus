"""Slice 5 B1 configuration contract tests; all values are synthetic."""

import subprocess
import sys
from pathlib import Path

import pytest

from image_clarus.config import DEFAULTS, ConfigurationError, resolve_config
from image_clarus.stage_registry import STAGES

ROOT = Path(__file__).resolve().parents[2]
STAGE_NAMES = tuple(stage.name for stage in STAGES)


def _yaml_config(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _model_config(stage="desc", value=1):
    return (
        "providers:\n"
        "  synthetic-provider:\n"
        "    base_url: http://127.0.0.1:9/v1\n"
        "models:\n"
        "  synthetic-model:\n"
        "    provider: synthetic-provider\n"
        "    model_id: fictional-model\n"
        "stages:\n"
        f"  {stage}:\n"
        "    model: synthetic-model\n"
        f"    max_concurrent_requests: {value}\n"
    )


def test_common_configuration_keys_match_every_registered_stage():
    assert set(DEFAULTS["stages"]) == set(STAGE_NAMES)
    for name in STAGE_NAMES:
        assert DEFAULTS["stages"][name]["max_concurrent_requests"] == 1


def _resolve_stage(stage, overrides=(), **kwargs):
    setup = []
    if stage in {"desc", "json"}:
        setup = [
            "providers.synthetic-provider.base_url=http://127.0.0.1:9/v1",
            "models.synthetic-model.provider=synthetic-provider",
            "models.synthetic-model.model_id=fictional-model",
            f"stages.{stage}.model=synthetic-model",
        ]
    return resolve_config(
        stages=(stage,),
        discovery_paths=(),
        overrides=[*setup, *overrides],
        runtime_preflight=False,
        **kwargs,
    )


@pytest.mark.parametrize("stage", STAGE_NAMES)
@pytest.mark.parametrize("value", [1, 2, 3, 17])
def test_each_registered_stage_resolves_positive_integer(stage, value):
    config = _resolve_stage(stage, [f"stages.{stage}.max_concurrent_requests={value}"])
    assert config["stages"][stage]["max_concurrent_requests"] == value


@pytest.mark.parametrize("stage", STAGE_NAMES)
def test_each_registered_stage_defaults_to_one(stage):
    config = _resolve_stage(stage)

    assert config["stages"][stage]["max_concurrent_requests"] == 1


@pytest.mark.parametrize("stage", STAGE_NAMES)
@pytest.mark.parametrize(
    "yaml_value",
    ["true", "false", "0", "-1", "1.0", "'2'", "null", "[]", "{}"],
)
def test_selected_stage_rejects_non_positive_or_non_integer_values(
    tmp_path, stage, yaml_value
):
    path = _yaml_config(
        tmp_path, f"stages:\n  {stage}:\n    max_concurrent_requests: {yaml_value}\n"
    )
    with pytest.raises(
        ConfigurationError,
        match=rf"stages\.{stage}\.max_concurrent_requests: expected a positive integer",
    ):
        resolve_config(
            stages=(stage,),
            config_file=path,
            runtime_preflight=False,
        )


@pytest.mark.parametrize("stage", STAGE_NAMES)
def test_leaf_override_wins_yaml_and_later_leaf_override_wins_earlier(stage):
    config = _resolve_stage(
        stage,
        [
            f"stages.{stage}.max_concurrent_requests=3",
            f"stages.{stage}.max_concurrent_requests=2",
        ],
    )
    assert config["stages"][stage]["max_concurrent_requests"] == 2


def test_yaml_value_is_overridden_by_set_leaf(tmp_path):
    path = _yaml_config(tmp_path, "stages:\n  xmp:\n    max_concurrent_requests: 3\n")
    config = resolve_config(
        stages=("xmp",),
        config_file=path,
        overrides=["stages.xmp.max_concurrent_requests=2"],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 2


@pytest.mark.parametrize(
    "override_value",
    ["true", "false", "0", "-1", "1.0", "'2'", "null", "[]", "{}"],
)
def test_override_rejects_non_positive_or_non_integer_values(override_value):
    with pytest.raises(ConfigurationError):
        resolve_config(
            stages=("xmp",),
            discovery_paths=(),
            overrides=[f"stages.xmp.max_concurrent_requests={override_value}"],
            runtime_preflight=False,
        )


@pytest.mark.parametrize("yaml_value", ["0", "-1"])
def test_later_leaf_override_repairs_earlier_invalid_yaml_scalar(tmp_path, yaml_value):
    path = _yaml_config(
        tmp_path,
        f"stages:\n  xmp:\n    max_concurrent_requests: {yaml_value}\n",
    )
    config = resolve_config(
        stages=("xmp",),
        config_file=path,
        overrides=["stages.xmp.max_concurrent_requests=2"],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 2


@pytest.mark.parametrize("earlier", ["0", "-1"])
def test_later_leaf_override_repairs_earlier_invalid_override_scalar(earlier):
    config = resolve_config(
        stages=("xmp",),
        discovery_paths=(),
        overrides=[
            f"stages.xmp.max_concurrent_requests={earlier}",
            "stages.xmp.max_concurrent_requests=2",
        ],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 2


def test_parent_stages_replacement_restores_defaults_for_all_stages():
    config = resolve_config(
        stages=("xmp",),
        discovery_paths=(),
        overrides=[
            "stages.xmp.max_concurrent_requests=3",
            "stages={}",
        ],
        runtime_preflight=False,
    )
    assert config["stages"] == DEFAULTS["stages"]


def test_parent_replacement_discards_previous_leaf_and_defaults_are_reapplied():
    config = resolve_config(
        stages=("xmp",),
        discovery_paths=(),
        overrides=[
            "stages.xmp.max_concurrent_requests=3",
            "stages.xmp={}",
        ],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 1
    assert (
        config["stages"]["xmp"]["tag_limit"] == DEFAULTS["stages"]["xmp"]["tag_limit"]
    )


def test_leaf_override_after_parent_replacement_sets_new_value():
    config = resolve_config(
        stages=("xmp",),
        discovery_paths=(),
        overrides=["stages.xmp={}", "stages.xmp.max_concurrent_requests=2"],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 2


@pytest.mark.parametrize("bad_mapping", ["{unexpected: 9}", "{child: {nested: 1}}"])
def test_unknown_mapping_child_cannot_be_repaired_by_later_leaf_override(
    bad_mapping,
):
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(
            stages=("xmp",),
            discovery_paths=(),
            overrides=[
                f"stages.xmp.max_concurrent_requests={bad_mapping}",
                "stages.xmp.max_concurrent_requests=2",
            ],
            runtime_preflight=False,
        )


def test_yaml_mapping_child_at_leaf_is_rejected_even_when_later_replaced(tmp_path):
    path = _yaml_config(
        tmp_path,
        "stages:\n  xmp:\n    max_concurrent_requests:\n      nested: 1\n",
    )
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(
            stages=("xmp",),
            config_file=path,
            overrides=["stages.xmp.max_concurrent_requests=2"],
            runtime_preflight=False,
        )


def test_invalid_known_value_in_unselected_stage_is_not_validated_until_selected(
    tmp_path,
):
    path = _yaml_config(
        tmp_path,
        "stages:\n  json:\n    max_concurrent_requests: 0\n",
    )
    config = resolve_config(stages=("xmp",), config_file=path, runtime_preflight=False)
    assert config["stages"]["json"]["max_concurrent_requests"] == 0
    with pytest.raises(ConfigurationError, match="stages.json.max_concurrent_requests"):
        resolve_config(stages=("json",), config_file=path, runtime_preflight=False)


def test_unknown_setting_in_unselected_stage_is_still_rejected(tmp_path):
    path = _yaml_config(tmp_path, "stages:\n  json:\n    future_setting: true\n")
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(stages=("xmp",), config_file=path, runtime_preflight=False)


def test_unknown_override_path_in_unselected_stage_is_rejected():
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(
            stages=("xmp",),
            discovery_paths=(),
            overrides=["stages.json.future_setting=2"],
            runtime_preflight=False,
        )


def test_unknown_stage_is_rejected_even_when_not_selected(tmp_path):
    path = _yaml_config(
        tmp_path, "stages:\n  fictional:\n    max_concurrent_requests: 2\n"
    )
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(stages=("xmp",), config_file=path, runtime_preflight=False)


def test_selected_xmp_setting_needs_no_model_or_provider():
    config = resolve_config(
        stages=("xmp",),
        discovery_paths=(),
        overrides=["stages.xmp.max_concurrent_requests=3"],
        runtime_preflight=False,
    )
    assert config["stages"]["xmp"]["max_concurrent_requests"] == 3
    assert config["models"] == {}
    assert config["providers"] == {}


def test_sequential_override_does_not_rewrite_configured_limit():
    config = resolve_config(
        stages=("desc",),
        discovery_paths=(),
        overrides=[
            "providers.synthetic-provider.base_url=http://127.0.0.1:9/v1",
            "models.synthetic-model.provider=synthetic-provider",
            "models.synthetic-model.model_id=fictional-model",
            "stages.desc.model=synthetic-model",
            "stages.desc.max_concurrent_requests=3",
        ],
        inter_stage_concurrency=False,
        runtime_preflight=False,
    )
    assert config["stages"]["desc"]["max_concurrent_requests"] == 3
    assert config["pipeline"]["inter_stage_concurrency"] is False


def test_management_mode_discards_processing_config_but_keeps_global_key_checks(
    tmp_path,
):
    path = _yaml_config(
        tmp_path,
        "stages:\n  desc:\n    max_concurrent_requests: 0\n"
        "models:\n  unused: {model_id: synthetic}\n",
    )
    config = resolve_config(config_file=path, management=True)
    assert config["stages"] == DEFAULTS["stages"]
    assert config["models"] == {}
    assert config["stages"]["desc"]["max_concurrent_requests"] == 1

    invalid = _yaml_config(tmp_path, "stages:\n  desc:\n    unknown: value\n")
    with pytest.raises(ConfigurationError, match="unknown key"):
        resolve_config(config_file=invalid, management=True)


def test_cli_dry_run_and_empty_batch_validate_setting_without_runtime_preflight(
    tmp_path,
):
    folder = tmp_path / "empty"
    folder.mkdir()
    config = _yaml_config(tmp_path, _model_config("desc", 3))

    def run(*args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "image_clarus",
                "process",
                str(folder),
                "--stages",
                "desc",
                "--config",
                str(config),
                *args,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    dry = run("--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "planned" in dry.stdout.lower() or "no" in dry.stdout.lower()
    assert not (folder / "unused.desc.txt").exists()

    empty = run("--no-inter-stage-concurrency")
    assert empty.returncode == 0, empty.stderr
    assert empty.stdout

    invalid = _yaml_config(tmp_path, _model_config("desc", 0))
    config_backup = config.read_text(encoding="utf-8")
    try:
        config.write_text(invalid.read_text(encoding="utf-8"), encoding="utf-8")
        rejected = run("--dry-run")
    finally:
        config.write_text(config_backup, encoding="utf-8")
    assert rejected.returncode == 2
    assert "stages.desc.max_concurrent_requests" in rejected.stderr
    assert "plan incomplete" in rejected.stderr
