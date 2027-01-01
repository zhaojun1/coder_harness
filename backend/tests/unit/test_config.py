"""F-48 分层配置：优先级、密钥来源、失败即报错。"""

from __future__ import annotations

import pytest

from app.config import ConfigError, load_config, redacted_dict

pytestmark = pytest.mark.unit


def _write_toml(tmp_path, text: str):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_secret(tmp_path, value: str, mode: int = 0o600):
    path = tmp_path / "provider_api_key"
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)
    return path


def test_defaults_match_documented_values():
    cfg = load_config(environ={}, secret_file=None)
    assert cfg.server.port == 8000
    assert cfg.server.host == "0.0.0.0"
    assert cfg.workspace.allowed_roots == ["/workspace"]
    assert cfg.log.level == "INFO"
    assert cfg.engine.max_steps_per_turn == 50
    assert cfg.provider.timeout_s == 120
    assert cfg.provider.max_output_tokens == 4096
    assert cfg.context.trim.head_lines == 200
    assert cfg.sandbox.network == "none"
    assert cfg.safety.redact.enabled is True


def test_file_overrides_defaults_and_keeps_rest(tmp_path):
    path = _write_toml(tmp_path, "[server]\nport = 9001\n")
    cfg = load_config(environ={}, config_path=path, secret_file=None)
    assert cfg.server.port == 9001
    assert cfg.server.host == "0.0.0.0"


def test_env_overrides_file(tmp_path):
    path = _write_toml(tmp_path, "[server]\nport = 9001\n")
    cfg = load_config(
        environ={"WCA_SERVER_PORT": "9002"}, config_path=path, secret_file=None
    )
    assert cfg.server.port == 9002


def test_cli_overrides_env_and_file(tmp_path):
    path = _write_toml(tmp_path, "[server]\nport = 9001\n")
    cfg = load_config(
        argv=["--server.port", "9003"],
        environ={"WCA_SERVER_PORT": "9002"},
        config_path=path,
        secret_file=None,
    )
    assert cfg.server.port == 9003


def test_env_parses_json_for_list_and_bool():
    cfg = load_config(
        environ={
            "WCA_SERVER_CORS_ORIGINS": '["http://a"]',
            "WCA_CONTEXT_DEDUP_ENABLED": "false",
        },
        secret_file=None,
    )
    assert cfg.server.cors_origins == ["http://a"]
    assert cfg.context.dedup.enabled is False


def test_config_path_from_env(tmp_path):
    path = _write_toml(tmp_path, '[log]\nlevel = "DEBUG"\n')
    cfg = load_config(environ={"WCA_CONFIG": str(path)}, secret_file=None)
    assert cfg.log.level == "DEBUG"


def test_unknown_key_in_file_fails(tmp_path):
    path = _write_toml(tmp_path, "[server]\nprot = 1\n")
    with pytest.raises(ConfigError):
        load_config(environ={}, config_path=path, secret_file=None)


def test_unknown_env_var_fails_without_echoing_value():
    with pytest.raises(ConfigError) as exc:
        load_config(environ={"WCA_SERVER_PROT": "supersecret"}, secret_file=None)
    assert "WCA_SERVER_PROT" in str(exc.value)
    assert "supersecret" not in str(exc.value)


def test_unknown_cli_key_fails():
    with pytest.raises(ConfigError):
        load_config(argv=["--server.prot", "1"], environ={}, secret_file=None)


def test_secret_in_config_file_rejected(tmp_path):
    path = _write_toml(tmp_path, '[provider]\napi_key = "sk-file"\n')
    with pytest.raises(ConfigError) as exc:
        load_config(environ={}, config_path=path, secret_file=None)
    assert "provider.api_key" in str(exc.value)
    assert "sk-file" not in str(exc.value)


def test_secret_on_command_line_rejected():
    with pytest.raises(ConfigError):
        load_config(
            argv=["--provider.api_key", "sk-cli"], environ={}, secret_file=None
        )


def test_secret_from_env():
    cfg = load_config(environ={"WCA_PROVIDER_API_KEY": "sk-env"}, secret_file=None)
    assert cfg.provider.api_key == "sk-env"


def test_secret_from_file_when_env_absent(tmp_path):
    secret = _write_secret(tmp_path, "sk-file\n")
    cfg = load_config(environ={}, secret_file=secret)
    assert cfg.provider.api_key == "sk-file"


def test_env_secret_wins_over_file(tmp_path):
    secret = _write_secret(tmp_path, "sk-file")
    cfg = load_config(
        environ={"WCA_PROVIDER_API_KEY": "sk-env"}, secret_file=secret
    )
    assert cfg.provider.api_key == "sk-env"


def test_loose_secret_file_permission_rejected(tmp_path):
    secret = _write_secret(tmp_path, "sk-file", mode=0o644)
    with pytest.raises(ConfigError) as exc:
        load_config(environ={}, secret_file=secret)
    assert "600" in str(exc.value)


def test_type_error_fails_instead_of_guessing(tmp_path):
    path = _write_toml(tmp_path, '[server]\nport = "not-a-number"\n')
    with pytest.raises(ConfigError):
        load_config(environ={}, config_path=path, secret_file=None)


def test_missing_config_file_fails(tmp_path):
    with pytest.raises(ConfigError):
        load_config(environ={}, config_path=tmp_path / "nope.toml", secret_file=None)


def test_validation_error_never_leaks_secret_value(tmp_path):
    path = _write_toml(tmp_path, '[server]\nport = "oops"\n')
    with pytest.raises(ConfigError) as exc:
        load_config(
            environ={"WCA_PROVIDER_API_KEY": "sk-leak"},
            config_path=path,
            secret_file=None,
        )
    assert "sk-leak" not in str(exc.value)


def test_redacted_dict_masks_secrets_only():
    cfg = load_config(
        environ={"WCA_PROVIDER_API_KEY": "sk-env", "WCA_AUTH_TOKEN": "tok"},
        secret_file=None,
    )
    data = redacted_dict(cfg)
    assert data["provider"]["api_key"] == "***"
    assert data["auth"]["token"] == "***"
    assert data["provider"]["model"] == ""
    assert data["server"]["port"] == 8000


def test_redacted_dict_marks_unset_secret_as_empty():
    data = redacted_dict(load_config(environ={}, secret_file=None))
    assert data["provider"]["api_key"] == ""
