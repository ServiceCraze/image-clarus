"""B5 CLI routing and metadata-only compatibility checks."""

import sys
from pathlib import Path

import pytest

from image_clarus import cli


def _config(path):
    path.write_text(
        "providers:\n"
        "  local:\n"
        "    base_url: http://127.0.0.1:9/v1\n"
        "models:\n"
        "  synthetic:\n"
        "    provider: local\n"
        "    model_id: fictional-model\n"
        "stages:\n"
        "  desc:\n"
        "    model: synthetic\n"
        "  json:\n"
        "    model: synthetic\n"
    )
    return path


def _invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["image-clarus", "process", *map(str, args)])
    return cli.main()


@pytest.mark.parametrize("setting", [None, "stages.desc.max_concurrent_requests=1"])
def test_default_and_explicit_one_keep_literal_single_image_output(
    tmp_path, monkeypatch, capsys, setting
):
    image = tmp_path / "one.jpg"
    image.write_bytes(b"synthetic image")
    (tmp_path / "one.jpg.desc.txt").write_text("existing output")
    config = _config(tmp_path / "config.yaml")
    args = [str(image), "--stages", "desc", "--config", str(config)]
    if setting is not None:
        args.extend(("--set", setting))

    assert _invoke(monkeypatch, *args) == 0
    output = capsys.readouterr()
    assert output.out == "desc: skipped — reason=output_exists\n"
    assert output.err == ""
    assert image.read_bytes() == b"synthetic image"


def test_sequential_mode_preserves_high_configured_limit_and_skips_existing_output(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "one.jpg"
    image.write_bytes(b"synthetic image")
    (tmp_path / "one.jpg.desc.txt").write_text("existing output")
    config = _config(tmp_path / "config.yaml")
    config.write_text(
        config.read_text() + "    max_concurrent_requests: 3\n"
        "pipeline:\n  inter_stage_concurrency: true\n"
    )

    assert (
        _invoke(
            monkeypatch,
            str(tmp_path),
            "--stages",
            "desc",
            "--config",
            str(config),
            "--no-inter-stage-concurrency",
        )
        == 0
    )
    output = capsys.readouterr()
    assert "summary images=1 admitted=0 no_work=1 excluded=0" in output.out
    assert "skip stage=desc reason=output_exists count=1" in output.out
    assert output.err == ""


def test_single_directory_and_pattern_preserve_batch_routing_with_one_match(
    tmp_path, monkeypatch, capsys
):
    image = tmp_path / "one.jpg"
    image.write_bytes(b"synthetic image")
    config = _config(tmp_path / "config.yaml")

    for selection in (str(tmp_path), str(tmp_path / "*.jpg")):
        assert (
            _invoke(
                monkeypatch,
                selection,
                "--stages",
                "json",
                "--config",
                str(config),
            )
            == 0
        )
        output = capsys.readouterr()
        assert "summary images=1 admitted=0 no_work=1 excluded=0" in output.out
        assert "skip stage=json reason=missing_prerequisite count=1" in output.out
        assert "json: skipped" not in output.out
        assert output.err == ""


def test_empty_and_dry_run_avoid_runtime_preflight_state_provider_and_writes(
    tmp_path, monkeypatch, capsys
):
    from image_clarus import config as config_module
    from image_clarus.artifacts import ArtifactService
    from image_clarus.providers.openai_compatible import OpenAICompatible
    from image_clarus.state.service import StateService

    empty = tmp_path / "empty"
    empty.mkdir()
    image = tmp_path / "one.jpg"
    image.write_bytes(b"synthetic image")
    settings = _config(tmp_path / "config.yaml")
    before = {
        path.relative_to(tmp_path): (path.read_bytes() if path.is_file() else None)
        for path in tmp_path.rglob("*")
    }

    def forbidden(*_args, **_kwargs):
        raise AssertionError("runtime-only operation reached")

    monkeypatch.setattr(config_module.shutil, "which", forbidden)
    monkeypatch.setattr(StateService, "select", forbidden)
    monkeypatch.setattr(ArtifactService, "write", forbidden)
    monkeypatch.setattr(OpenAICompatible, "__init__", forbidden)
    image_inputs = {
        image,
        Path(str(image) + ".desc.txt"),
        Path(str(image) + ".desc.json"),
    }
    original_open = Path.open
    in_cli = True

    def metadata_only_open(path, mode="r", *args, **kwargs):
        if in_cli and path in image_inputs and "r" in mode:
            raise AssertionError("dry-run or empty processing read image metadata")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", metadata_only_open)

    for selection, extra in ((empty, ()), (image, ("--dry-run",))):
        assert (
            _invoke(
                monkeypatch,
                str(selection),
                "--stages",
                "desc",
                "--config",
                str(settings),
                *extra,
            )
            == 0
        )
        output = capsys.readouterr()
        assert output.err == ""
        if extra:
            assert "plan complete images=1" in output.out
        else:
            assert "summary images=0" in output.out

    in_cli = False
    after = {
        path.relative_to(tmp_path): (path.read_bytes() if path.is_file() else None)
        for path in tmp_path.rglob("*")
    }
    assert after == before
